"""The release gate for source availability, exact versions and licence notices (scripts/release/source_gate.py, owner ruling 2026-12-25), and its wiring:
release_manifest.py validate --files / source-check / verbatim-sources, release-publish.yml (group snap: its source files only), snap-railsapps.yml
(no Store upload without the published sources), and the privacy checks that do not read verified upstream source bytes but scan everything else.
Offline; synthetic installers, inventories and indexes."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from .linux_bundle_fixtures import appimage_runtime

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "c" * 40


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


G = _load("source_gate", ROOT / "scripts" / "release" / "source_gate.py")
RM = _load("release_manifest_for_gate", ROOT / "scripts" / "release" / "release_manifest.py")
INV, SRC = G.INV, G.SRC


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ── installers with a Licenses folder ───────────────────────────────────────────────────────────────────────────────────────────────

def licenses(commit=COMMIT, missing=(), offer=True, partial=False, notices=True) -> dict:
    d = "usr/lib/Agentic Apps R0-prime/Licenses/"
    out = {d + "LICENSE": b"AGPL\n"}
    if notices:
        out[d + "THIRD_PARTY_NOTICES.txt"] = b"notices\n"
    if offer:
        out[d + "SOURCE-OFFER.md"] = f"- agentic-os source commit: `{commit}`\n".encode()
    if partial:
        out[d + "SOURCE-OFFER.md.partial"] = b"incomplete\n"
    out[d + "NOTICES_MISSING.json"] = json.dumps(list(missing)).encode()
    return out


def make_deb(path: Path, files: dict) -> Path:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, content in sorted(files.items()):
            ti = tarfile.TarInfo("./" + name)
            ti.size = len(content)
            t.addfile(ti, io.BytesIO(content))
    data = buf.getvalue()
    out = b"!<arch>\n"
    for name, blob in (("debian-binary", b"2.0\n"), ("control.tar.gz", b""), ("data.tar.gz", data)):
        out += f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(blob):<10}`\n".encode() + blob + (b"\n" if len(blob) % 2 else b"")
    path.write_bytes(out)
    return path


@pytest.mark.parametrize("kw,text", [
    ({}, None),
    ({"offer": False}, "no SOURCE-OFFER.md"),
    ({"partial": True}, "SOURCE-OFFER.md.partial ships"),
    ({"missing": [{"name": "libfoo", "version": "1.0"}]}, "1 components ship without their licence text: libfoo 1.0"),
    ({"commit": "d" * 40}, "does not name the group's source commit"),
])
def test_every_installers_licenses_folder_must_carry_a_complete_offer_of_its_commit_and_every_notice(tmp_path, kw, text):
    deb = make_deb(tmp_path / "app_amd64.deb", licenses(**kw))
    got = G.licences_problems(deb, COMMIT)
    assert (got == []) if text is None else any(text in p for p in got), got


def test_an_installer_without_a_licenses_folder_or_that_cannot_be_opened_is_refused(tmp_path):
    assert any("no Licenses folder" in p for p in G.licences_problems(make_deb(tmp_path / "a.deb", {"usr/bin/x": b"x"}), COMMIT))
    junk = tmp_path / "b.msi"
    junk.write_bytes(b"not an installer")
    assert any("could not be opened" in p and "fails closed" in p for p in G.licences_problems(junk, COMMIT))
    notdeb = tmp_path / "c.deb"
    notdeb.write_bytes(b"nope")
    assert any("could not be opened" in p for p in G.licences_problems(notdeb, COMMIT))


@pytest.mark.skipif(not (shutil.which("mksquashfs") and shutil.which("unsquashfs")), reason="squashfs-tools not installed")
def test_an_appimage_is_opened_without_writing_beside_the_staged_file(tmp_path):
    tree = tmp_path / "tree"
    for rel, content in licenses().items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_bytes(content)
    sq = tmp_path / "fs.sqfs"
    subprocess.run(["mksquashfs", str(tree), str(sq), "-quiet", "-no-progress", "-noappend"], check=True, capture_output=True)
    staged = tmp_path / "publish"
    staged.mkdir()
    img = staged / "App_amd64.AppImage"
    img.write_bytes(appimage_runtime() + sq.read_bytes())
    assert G.licences_problems(img, COMMIT) == []
    assert sorted(p.name for p in staged.iterdir()) == ["App_amd64.AppImage"], "nothing is written into the staged directory"


# ── an AppImage or snap group's inventories, source index and sources ───────────────────────────────────────────────────────────────

def fake_archive(files: dict):
    lines = [f" {sha(b)} {len(b)} {n}" for n, b in sorted(files.items())]
    dsc = ("Source: foo\nChecksums-Sha256:\n" + "\n".join(lines) + "\n").encode()
    allf = dict(files, **{"foo_1.2-3.dsc": dsc})

    def get_json(url):
        if "getPublishedSources" in url:
            return {"entries": [{"source_package_name": "foo", "source_package_version": "1.2-3", "self_link": "https://api.launchpad.net/pub/1"}]}
        return [{"url": "https://launchpad.net/x/" + n, "sha256": sha(b), "size": len(b)} for n, b in allf.items()]
    return (lambda url: allf[url.rsplit("/", 1)[-1]]), get_json


def inventory(snap_sha: str, arch: str) -> dict:
    return {"schema": INV.SCHEMA, "artifact": {"name": f"railsapps_0.1.12_{arch}.snap", "sha256": snap_sha, "kind": "snap", "arch": arch, "size": 1},
            "files": [], "tools": [], "unresolved": [],
            "packages": [{"package": "libfoo1", "version": "1.2-3", "architecture": arch, "source": "foo", "source_version": "1.2-3", "files": [],
                          "notice": {"path": "usr/share/doc/libfoo1/copyright", "sha256": "0" * 64}}]}


@pytest.fixture()
def snapcase(tmp_path):
    """A snap group whose release files (inventories, index, sources) are staged in files/, and the manifest group that names them."""
    files = tmp_path / "files"
    files.mkdir()
    get, get_json = fake_archive({"foo_1.2.orig.tar.xz": b"orig", "foo_1.2-3.debian.tar.xz": b"debian"})
    snaps = {"amd64": sha(b"snap-amd64"), "arm64": sha(b"snap-arm64")}
    invs = [inventory(s, a) for a, s in snaps.items()]
    index = SRC.fetch(invs, files, INV.load_tools(), get, get_json)
    arts = []
    for a, s in snaps.items():
        arts.append({"file": f"railsapps_0.1.12_{a}.snap", "role": "installer", "variant": f"linux-{a} (snap)", "sha256": s, "size": 10, "build_artifact": f"snap-{a}"})
    for inv in invs:
        name = f"snap-inventory-{inv['artifact']['arch']}.json"
        (files / name).write_text(json.dumps(inv))
        arts.append({"file": name, "role": "source-inventory", "sha256": INV.sha256_file(files / name), "size": (files / name).stat().st_size, "build_artifact": "snap-sources"})
    (files / "snap-sources-index.json").write_text(json.dumps(index))
    arts.append({"file": "snap-sources-index.json", "role": "source-index", "sha256": INV.sha256_file(files / "snap-sources-index.json"),
                 "size": (files / "snap-sources-index.json").stat().st_size, "build_artifact": "snap-sources"})
    for p in index["packages"]:
        for f in p["files"]:
            arts.append({"file": f["asset"], "role": "source", "sha256": f["sha256"], "size": f["size"], "build_artifact": "snap-sources"})
    group = {"status": "qualified", "channel": "snap-store", "source": {"commit": COMMIT, "tree": "t" * 40}, "artifacts": arts,
             "build": [{"workflow": "snap-railsapps.yml", "run_id": "1", "artifacts": ["snap-amd64", "snap-arm64", "snap-sources"]}]}
    return {"files": files, "group": group, "get_json": get_json, "index": index, "invs": invs, "snaps": snaps}


def test_a_complete_snap_group_passes_and_needs_every_role(snapcase):
    g = snapcase["group"]
    assert G.roles_problems("snap", g) == []
    assert G.bundle_problems("snap", g, snapcase["files"]) == []
    for role, text in (("source-inventory", "each installer needs the inventory"), ("source-index", "0 source indexes"), ("source", "no source files")):
        less = copy.deepcopy(g)
        less["artifacts"] = [a for a in less["artifacts"] if a["role"] != role]
        assert any(text in p for p in G.roles_problems("snap", less)), role
    assert G.roles_problems("linux-deb", {"artifacts": []}) == []


def test_an_inventory_of_another_installer_is_refused(snapcase):
    g = copy.deepcopy(snapcase["group"])
    inst = next(a for a in g["artifacts"] if a["role"] == "installer")
    inst["sha256"] = "9" * 64
    probs = G.bundle_problems("snap", g, snapcase["files"])
    assert any("which is not an installer of the group" in p for p in probs)
    assert any("0 source inventories of this installer" in p for p in probs)


def test_an_inventory_with_a_problem_refuses_the_group(snapcase):
    f = snapcase["files"] / "snap-inventory-amd64.json"
    inv = json.loads(f.read_text())
    inv["unresolved"] = ["usr/bin/docker"]
    f.write_text(json.dumps(inv))
    assert any("usr/bin/docker: not attributed" in p for p in G.bundle_problems("snap", snapcase["group"], snapcase["files"]))


def test_every_index_file_is_a_source_file_of_the_manifest_and_nothing_else_is(snapcase):
    g = copy.deepcopy(snapcase["group"])
    g["artifacts"] = [a for a in g["artifacts"] if a.get("file") != "foo_1.2.orig.tar.xz"]
    g["artifacts"].append({"file": "stray.tar.xz", "role": "source", "sha256": "1" * 64, "size": 1, "build_artifact": "snap-sources"})
    probs = G.bundle_problems("snap", g, snapcase["files"])
    assert any("foo_1.2.orig.tar.xz (source of foo_1.2.orig.tar.xz) is not a source file of the group" in p for p in probs)
    assert any("stray.tar.xz has role source but is not in the source index" in p for p in probs)
    (snapcase["files"] / "foo_1.2.orig.tar.xz").write_bytes(b"changed")
    assert any("sha256 or size differs from the index" in p for p in G.bundle_problems("snap", snapcase["group"], snapcase["files"]))


def test_an_index_that_misses_a_source_an_inventory_needs_is_refused(snapcase):
    f = snapcase["files"] / "snap-inventory-arm64.json"
    inv = json.loads(f.read_text())
    inv["packages"][0]["source_version"] = "1.2-4"
    f.write_text(json.dumps(inv))
    assert any("needs foo 1.2-4, which is not in the index" in p for p in G.bundle_problems("snap", snapcase["group"], snapcase["files"]))


# ── what the privacy scan does not read: only verified upstream bytes ───────────────────────────────────────────────────────────────

def test_only_source_files_verified_as_the_archives_bytes_skip_the_privacy_scan(snapcase):
    doc = {"groups": {"snap": snapcase["group"]}}
    names, probs = G.verbatim_assets(doc, ["snap"], snapcase["files"], get_json=snapcase["get_json"])
    assert probs == [] and names == sorted(f["asset"] for p in snapcase["index"]["packages"] for f in p["files"])
    assert "snap-sources-index.json" not in names and not any(n.startswith("snap-inventory") for n in names)
    lying = lambda url: [dict(x, sha256="0" * 64) for x in snapcase["get_json"](url)] if "sourceFileUrls" in url else snapcase["get_json"](url)
    names, probs = G.verbatim_assets(doc, ["snap"], snapcase["files"], get_json=lying)
    assert names == [] and any("is not the archive's file" in p for p in probs)


def test_a_downloaded_release_sets_aside_only_the_verified_files_its_index_lists(snapcase, tmp_path):
    d = snapcase["files"]
    (d / "EVIDENCE.txt").write_text("ours\n")
    names, probs = G.verbatim_in_directory(d, get_json=snapcase["get_json"])
    assert probs == [] and "EVIDENCE.txt" not in names and "foo_1.2.orig.tar.xz" in names
    assert not any(n.endswith(".json") for n in names)
    empty = tmp_path / "old-release"
    empty.mkdir()
    (empty / "App.deb").write_bytes(b"x")
    assert G.verbatim_in_directory(empty) == ([], [])


def test_runtime_sources_are_anchored_by_their_pins_or_a_fresh_git_archive():
    tools = INV.load_tools()
    pins = SRC.runtime_pins(tools)
    fuse = pins["fuse-3.15.0.tar.xz"]
    pkg = {"source": "type2-runtime", "version": "x", "origin": "appimage-runtime",
           "files": [{"name": "fuse-3.15.0.tar.xz", "sha256": fuse["sha256"]},
                     {"name": "type2-runtime-fedfad51acc2860b2916a1eef32ba4a500ff31ef.tar", "sha256": sha(b"archive")}]}
    assert SRC.anchor_problems(pkg, tools, archive=lambda u, c, n: b"archive") == []
    assert any("not a git archive of the pinned commit" in p for p in SRC.anchor_problems(pkg, tools, archive=lambda u, c, n: b"other"))
    pkg["files"][0]["sha256"] = "0" * 64
    assert any("not the pinned release tarball" in p for p in SRC.anchor_problems(pkg, tools, archive=lambda u, c, n: b"archive"))


# ── before a Snap Store upload ──────────────────────────────────────────────────────────────────────────────────────────────────────

def release_of(files: Path, names) -> dict:
    return {"assets": [{"name": n, "digest": "sha256:" + INV.sha256_file(files / n), "size": (files / n).stat().st_size} for n in names]}


PUB = {"repository": "o/r", "tag": "t"}


def test_a_snap_is_uploaded_only_once_its_inventory_and_every_source_file_are_on_the_release(snapcase, tmp_path, monkeypatch):
    monkeypatch.setattr(G, "licences_problems", lambda snap, commit: [])
    monkeypatch.setattr(G, "completeness_problems", lambda snap, inv: [])
    monkeypatch.setattr(G, "licences_texts", lambda snap: ([], []))
    monkeypatch.setattr(G, "public_source_problems", lambda *a, **k: [])
    monkeypatch.setattr(G, "third_party_problems", lambda *a, **k: [])
    files = snapcase["files"]
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    for arch in ("amd64", "arm64"):
        (snaps / f"railsapps_0.1.12_{arch}.snap").write_bytes(f"snap-{arch}".encode())
    allnames = [p.name for p in files.iterdir()]
    assets = tmp_path / "assets"
    assets.mkdir()
    for n in allnames:
        if n.endswith(".json"):
            shutil.copy(files / n, assets / n)
    snap_list = sorted(snaps.glob("*.snap"))
    assert G.snap_sources_published(release_of(files, allnames), snap_list, assets, COMMIT, **PUB) == []
    without = [n for n in allnames if n != "foo_1.2.orig.tar.xz"]
    assert any("foo_1.2.orig.tar.xz" in p and "not an asset of the release" in p for p in G.snap_sources_published(release_of(files, without), snap_list, assets, COMMIT, **PUB))
    nodigest = release_of(files, allnames)
    for a in nodigest["assets"]:
        a["digest"] = None
    assert G.snap_sources_published(nodigest, snap_list, assets, COMMIT, **PUB)
    (snaps / "railsapps_0.1.12_amd64.snap").write_bytes(b"rebuilt")
    assert any("0 published inventories of this snap's sha256" in p for p in G.snap_sources_published(release_of(files, allnames), sorted(snaps.glob("*.snap")), assets, COMMIT, **PUB))
    assert G.snap_sources_published({"assets": []}, snap_list, assets, COMMIT, **PUB)


def test_the_snap_upload_also_checks_each_snaps_own_notices_and_its_inventory_against_its_files(snapcase, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(G, "licences_problems", lambda snap, commit: seen.append((snap.name, commit)) or ["NOTICE PROBLEM"])
    monkeypatch.setattr(G, "completeness_problems", lambda snap, inv: seen.append((snap.name, inv["artifact"]["arch"])) or ["COMPLETENESS PROBLEM"])
    monkeypatch.setattr(G, "licences_texts", lambda snap: (["offer"], ["notices"]))
    monkeypatch.setattr(G, "public_source_problems", lambda release, repo, tag, commit, offers, *rest: seen.append(("public", repo, tag, sorted(offers)))
                        or ["PUBLIC PROBLEM"])
    hosted = {}
    monkeypatch.setattr(G, "third_party_problems", lambda offers, report=None, http=None, hosted_assets=None, notices=None:
                        seen.append(("third-party", sorted(offers))) or hosted.update(assets=hosted_assets, notices=notices) or ["THIRD PARTY PROBLEM"])
    files = snapcase["files"]
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    (snaps / "railsapps_0.1.12_amd64.snap").write_bytes(b"snap-amd64")
    assets = tmp_path / "assets"
    shutil.copytree(files, assets)
    probs = G.snap_sources_published(release_of(files, [p.name for p in files.iterdir()]), sorted(snaps.glob("*.snap")), assets, COMMIT, **PUB)
    assert "NOTICE PROBLEM" in probs and "COMPLETENESS PROBLEM" in probs and "PUBLIC PROBLEM" in probs and "THIRD PARTY PROBLEM" in probs
    assert seen == [("public", "o/r", "t", ["railsapps_0.1.12_amd64.snap"]), ("third-party", ["railsapps_0.1.12_amd64.snap"]), ("railsapps_0.1.12_amd64.snap", "amd64"), ("railsapps_0.1.12_amd64.snap", COMMIT)]
    # owner ruling 2026-12-26: the hosted copies are checked against the release's own assets (their API sha256), the notices from each snap
    assert hosted["assets"] == {INV.sha256_file(p) for p in files.iterdir()} and hosted["notices"] == {"railsapps_0.1.12_amd64.snap": ["notices"]}


# ── release_manifest.py: --files runs the gate on every group; the snap group publishes its source files only ───────────────────────

def test_validate_with_files_opens_each_staged_installer_of_every_group(tmp_path):
    files = tmp_path / "publish"
    files.mkdir()
    good = make_deb(files / "App_amd64.deb", licenses())
    bad = make_deb(files / "App_arm64.deb", licenses(missing=[{"name": "x"}]))
    g = {"status": "qualified", "source": {"commit": COMMIT}, "artifacts": [
        {"file": good.name, "role": "installer", "sha256": INV.sha256_file(good)}, {"file": bad.name, "role": "installer", "sha256": INV.sha256_file(bad)}]}
    probs = RM.source_problems({"groups": {"linux-deb": g}}, ["linux-deb"], files)
    assert len(probs) == 1 and "App_arm64.deb" in probs[0] and "without their licence text" in probs[0]
    bad.unlink()
    assert any("App_arm64.deb: not staged" in p for p in RM.source_problems({"groups": {"linux-deb": g}}, ["linux-deb"], files))


def test_the_snap_groups_snaps_are_neither_fetched_nor_staged_nor_expected_on_the_release(snapcase, tmp_path):
    g = snapcase["group"]
    doc = {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"snap": g}}
    rows = RM.sources(doc, ["snap"])
    assert {r[3] for r in rows} == {"snap-sources"}
    dl = tmp_path / "dl" / "snap-sources"
    shutil.copytree(snapcase["files"], dl)
    staged = RM.stage(doc, ["snap"], tmp_path / "dl", tmp_path / "publish")
    assert not any(n.endswith(".snap") for n in staged)
    assert RM.file_problems(doc, ["snap"], tmp_path / "publish") == []
    assert RM.source_problems(doc, ["snap"], tmp_path / "publish") == []
    assert RM.verify_records(doc, ["snap"], tmp_path / "publish", ROOT, ROOT / "packaging" / "signing" / "release-signing-key.pub") == []


def test_a_source_asset_name_is_one_publish_star_sees_and_unique(snapcase):
    g = copy.deepcopy(snapcase["group"])
    g["artifacts"].append(dict(next(a for a in g["artifacts"] if a["role"] == "source")))
    doc = {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"snap": g}}
    assert any("two files would have the same name on the release" in p for p in RM.validate(doc, None, None, [], freeze={})["problems"])


# ── the workflows ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def steps_of(name, job):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())["jobs"][job]["steps"]


def test_release_publish_installs_the_openers_before_the_gate_and_checks_sources_before_the_scan():
    runs = [str(s.get("run", "")) for s in steps_of("release-publish.yml", "publish")]
    tools = next(i for i, r in enumerate(runs) if "apt-get install -y -qq 7zip msitools squashfs-tools" in r)
    files = next(i for i, r in enumerate(runs) if "release_manifest.py validate" in r and "--files publish" in r)
    verbatim = next(i for i, r in enumerate(runs) if "release_manifest.py verbatim-sources" in r)
    scan = next(i for i, r in enumerate(runs) if "privacy_scan.py scan" in r)
    create = next(i for i, r in enumerate(runs) if "gh release create" in r)
    assert tools < files < verbatim < scan < create and "zstd" in runs[tools]
    freeze = next(r for r in runs if "check_freeze.py --require-frozen" in r)
    assert '[ "$g" = snap ] || ARGS+=(--group "$g")' in freeze
    loop = next(r for r in runs if "release_manifest.py check-run" in r)
    assert '["groups"]["snap"]["source"]["commit"]' in loop


def test_the_scan_list_is_the_staged_files_minus_exactly_the_verified_sources(tmp_path):
    run = next(str(s["run"]) for s in steps_of("release-publish.yml", "publish") if "privacy_scan.py scan" in str(s.get("run", "")))
    lines = run.splitlines()
    i = next(k for k, ln in enumerate(lines) if ln.strip() == "SCAN=()")
    script = "\n".join(lines[i:i + 2]) + '\nprintf "%s\\n" "${SCAN[@]}"\n'
    pub = tmp_path / "publish"
    pub.mkdir()
    for n in ("App.AppImage", "foo_1.2.orig.tar.xz", "linux-appimage-sources-index.json", "foo_1.2.orig.tar.xz.bak"):
        (pub / n).write_bytes(b"x")
    (tmp_path / "verbatim.txt").write_text("foo_1.2.orig.tar.xz\n")
    r = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path)}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["publish/App.AppImage", "publish/foo_1.2.orig.tar.xz.bak", "publish/linux-appimage-sources-index.json"]


def test_the_snap_store_upload_is_refused_without_the_published_sources():
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "snap-railsapps.yml").read_text())
    assert doc[True if True in doc else "on"]["workflow_dispatch"]["inputs"]["release_tag"]["required"] is True
    steps = doc["jobs"]["publish"]["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    privacy = next(i for i, r in enumerate(runs) if "privacy_scan.py scan" in r)
    gate = next(i for i, r in enumerate(runs) if "source_gate.py snap-sources-published" in r)
    upload = next(i for i, r in enumerate(runs) if 'snapcraft upload "snaps/$name"' in r)
    assert privacy < gate < upload
    assert steps[gate].get("if") == steps[upload].get("if") and not steps[gate].get("continue-on-error")
    call = runs[gate][runs[gate].index("source_gate.py snap-sources-published"):]
    assert "||" not in call and "release_tag" in str(steps[gate].get("env", {})) + str(doc["jobs"]["publish"].get("env", {}))


def test_the_published_release_scan_sets_aside_only_verified_sources_before_scanning():
    runs = [str(s.get("run", "")) for s in steps_of("published-artifacts-acceptance.yml", "privacy")]
    aside = next(i for i, r in enumerate(runs) if "source_gate.py verbatim-in-directory --dir published/assets" in r)
    scan = next(i for i, r in enumerate(runs) if "privacy_scan.py scan" in r)
    assert aside < scan and "||" not in runs[aside]


def test_the_privacy_watch_skips_only_assets_whose_digest_is_a_verified_source(tmp_path, monkeypatch):
    publish = _load("publish_for_gate", ROOT / "scripts" / "release" / "publish.py")
    index = tmp_path / "linux-sources-index-1.json"
    index.write_text(json.dumps({"schema": SRC.SCHEMA, "packages": [{"files": [{"asset": "a.tar.xz", "sha256": "ab" * 32}]}]}))
    monkeypatch.setattr(G.SRC, "verified_sha256s", lambda idx, *a, **k: ({"ab" * 32}, []))
    monkeypatch.setitem(sys.modules, "source_gate", G)
    rel = {"assets": [{"name": index.name, "browser_download_url": index.as_uri()}, {"name": "a.tar.xz"}]}
    d = tmp_path / "w"
    d.mkdir()
    assert publish.verified_upstream_sources(rel, d) == ({"a.tar.xz": "ab" * 32}, {"a.tar.xz": index.name}, {index.name}, [])
    assert [p.name for p in d.iterdir()] == [index.name], "the index stays downloaded; the caller scans those bytes as an asset"
    assert publish.verified_upstream_sources({"assets": [{"name": "App.deb"}]}, d) == ({}, {}, set(), [])
    text = (ROOT / "scripts" / "release" / "publish.py").read_text()
    assert 'if name in upstream and asset.get("digest") == "sha256:" + upstream[name]:' in text


# ── review fixes: the inventory against the installer's own files (M4) ──────────────────────────────────────────────────────────────

needs_squashfs = pytest.mark.skipif(not (shutil.which("mksquashfs") and shutil.which("unsquashfs")), reason="squashfs-tools not installed")


def squash(tmp_path: Path, files: dict, links: dict = None) -> Path:
    tree = tmp_path / "tree"
    for rel, content in files.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_bytes(content)
    for rel, target in (links or {}).items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).symlink_to(target)
    sq = tmp_path / "fs.sqfs"
    subprocess.run(["mksquashfs", str(tree), str(sq), "-quiet", "-no-progress", "-noappend", "-all-root"], check=True, capture_output=True)
    return sq


def inventory_of(root: Path, kind: str, sha: str) -> dict:
    files = []
    for e in INV.walk(root):
        rec = dict(e)
        if e["path"].startswith("usr/lib/x86_64-linux-gnu/libfoo"):
            rec.update(origin="package", package="libfoo1", architecture="amd64")
        else:
            rec["origin"] = "link" if e["type"] == "symlink" else "first-party"
        files.append(rec)
    pkg_files = sorted(f["path"] for f in files if f.get("package") == "libfoo1")
    return {"schema": INV.SCHEMA, "artifact": {"name": "x", "sha256": sha, "kind": kind, "arch": "amd64", "size": 1}, "files": files, "tools": [],
            "unresolved": [], "packages": [{"package": "libfoo1", "version": "1.2-3", "architecture": "amd64", "source": "foo", "source_version": "1.2-3",
                                            "files": pkg_files, "notice": {"path": "usr/share/doc/libfoo1/copyright", "sha256": "0" * 64}}]}


BUNDLE = {"usr/bin/app": b"\x7fELF app", "usr/lib/x86_64-linux-gnu/libfoo.so.1.2": b"libfoo", "usr/share/doc/libfoo1/copyright": b"(c) foo\n"}


@needs_squashfs
@pytest.mark.parametrize("kind", ["snap", "appimage"])
def test_an_inventory_must_list_exactly_the_installers_files(tmp_path, kind):
    sq = squash(tmp_path, BUNDLE, {"usr/lib/x86_64-linux-gnu/libfoo.so.1": "libfoo.so.1.2"})
    inst = tmp_path / ("app.snap" if kind == "snap" else "App.AppImage")
    inst.write_bytes(sq.read_bytes() if kind == "snap" else appimage_runtime() + sq.read_bytes())
    root = tmp_path / "walked"
    INV.unsquash(inst, INV.runtime_facts(inst)["offset"] if kind == "appimage" else 0, root)
    inv = inventory_of(root, kind, INV.sha256_file(inst))
    assert G.completeness_problems(inst, inv) == []

    left_out = copy.deepcopy(inv)
    left_out["files"] = [f for f in left_out["files"] if f["path"] != "usr/bin/app"]
    assert any("1 files are in the installer but not" in p and "usr/bin/app" in p for p in G.completeness_problems(inst, left_out))

    other_bytes = copy.deepcopy(inv)
    next(f for f in other_bytes["files"] if f["path"] == "usr/bin/app")["sha256"] = "0" * 64
    probs = G.completeness_problems(inst, other_bytes)
    assert any("not (or not with these bytes)" in p for p in probs) and any("not in the installer" in p for p in probs)

    invented = copy.deepcopy(inv)
    invented["files"].append({"path": "usr/bin/ghost", "type": "file", "sha256": "1" * 64, "size": 1, "origin": "first-party"})
    assert any("1 inventory entries are not in the installer: usr/bin/ghost" in p for p in G.completeness_problems(inst, invented))

    relinked = copy.deepcopy(inv)
    next(f for f in relinked["files"] if f["type"] == "symlink")["target"] = "elsewhere"
    assert G.completeness_problems(inst, relinked)

    no_package = copy.deepcopy(inv)
    no_package["packages"] = []
    assert any("not among the inventory's packages" in p for p in G.completeness_problems(inst, no_package))


def test_an_inventory_that_disagrees_with_itself_is_refused():
    inv = {"files": [{"path": "a", "type": "file", "origin": "package", "package": "p", "architecture": "amd64"},
                     {"path": "b", "type": "file", "origin": "unresolved"}],
           "packages": [{"package": "p", "architecture": "amd64", "files": ["a", "c"]}], "unresolved": []}
    probs = G.consistency_problems(inv)
    assert any("p (amd64): its file list is not the files attributed to it" in p for p in probs)
    assert any("the unresolved list is not" in p for p in probs)
    inv["files"].append(dict(inv["files"][0]))
    assert any("lists 1 paths twice" in p for p in G.consistency_problems(inv))


def test_an_installer_that_cannot_be_walked_fails_closed(tmp_path):
    junk = tmp_path / "x.snap"
    junk.write_bytes(b"not squashfs")
    assert any("could not be opened" in p and "fails closed" in p for p in G.completeness_problems(junk, {"artifact": {"kind": "snap"}, "files": []}))
    assert any("not appimage or snap" in p for p in G.completeness_problems(junk, {"artifact": {"kind": "deb"}, "files": []}))


def test_staged_appimages_are_checked_against_their_inventories_and_snaps_at_the_store_upload(snapcase, monkeypatch):
    seen = []
    monkeypatch.setattr(G, "completeness_problems", lambda inst, inv: seen.append((inst.name, inv["artifact"]["arch"])) or [])
    assert G.bundle_problems("snap", snapcase["group"], snapcase["files"]) == [] and seen == []
    probs = G.bundle_problems("linux-appimage", snapcase["group"], snapcase["files"])
    assert sorted(p for p in probs if "not staged, so its inventory cannot be checked" in p) == [
        "linux-appimage/railsapps_0.1.12_amd64.snap: not staged, so its inventory cannot be checked against it",
        "linux-appimage/railsapps_0.1.12_arm64.snap: not staged, so its inventory cannot be checked against it"]
    for arch in ("amd64", "arm64"):
        (snapcase["files"] / f"railsapps_0.1.12_{arch}.snap").write_bytes(b"x")
    G.bundle_problems("linux-appimage", snapcase["group"], snapcase["files"])
    assert sorted(seen) == [("railsapps_0.1.12_amd64.snap", "amd64"), ("railsapps_0.1.12_arm64.snap", "arm64")]


# ── review fixes: an installer is published only as an installer (M2) ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["App.dmg", "App.MSI", "setup.exe", "a.deb", "A.AppImage", "a.snap", "a.rpm", "a.pkg", "a.msix"])
def test_a_file_named_like_an_installer_must_have_role_installer(name):
    g = {"artifacts": [{"file": name, "role": "evidence"}, {"file": "ok-" + name, "role": "installer"}, {"file": name + ".sha256", "role": "checksums"}]}
    assert G.installer_suffix_problems("windows", g) == [f"windows/{name}: named like an installer but its role is 'evidence': an installer is published only with role installer"]


# ── review fixes: one Ubuntu source file needed by both the AppImage and the snap group (B3) ────────────────────────────────────────

def two_groups(snapcase, other_sha=None):
    snap = snapcase["group"]
    app = copy.deepcopy(snap)
    app["channel"] = "github-release"
    shared = next(a for a in app["artifacts"] if a["role"] == "source")
    if other_sha:
        shared["sha256"] = other_sha
    app["artifacts"] = [a for a in app["artifacts"] if a["role"] == "source" and a is shared or a["role"] != "source"]
    for a in app["artifacts"]:
        if a["role"] == "source-inventory":
            a["file"] = a["file"].replace("snap-", "linux-appimage-")
        if a["role"] == "source-index":
            a["file"] = "linux-appimage-sources-index.json"
        if a["role"] == "installer":
            a["file"] = a["file"].replace(".snap", ".AppImage")
    return {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"snap": snap, "linux-appimage": app}}, shared["file"]


def test_a_source_file_may_be_in_both_groups_only_with_the_same_bytes(snapcase):
    doc, shared = two_groups(snapcase)
    assert RM.name_problems(doc["groups"]) == []
    doc, shared = two_groups(snapcase, other_sha="e" * 64)
    assert RM.name_problems(doc["groups"]) == [f"two files would have the same name on the release: ['{shared}']"]
    doc, shared = two_groups(snapcase)
    inv = next(a for a in doc["groups"]["linux-appimage"]["artifacts"] if a["role"] == "source-inventory")
    inv["file"] = "snap-inventory-amd64.json"                         # same name, not a source file: refused even with the same bytes
    assert any("snap-inventory-amd64.json" in p for p in RM.name_problems(doc["groups"]))


def test_one_publication_of_both_groups_stages_a_shared_source_file_once(snapcase, tmp_path):
    doc, shared = two_groups(snapcase)
    dl = tmp_path / "dl"
    shutil.copytree(snapcase["files"], dl / "snap-sources")
    staged = RM.stage({"release_tag": doc["release_tag"], "groups": {"snap": doc["groups"]["snap"]}}, ["snap"], dl, tmp_path / "p1")
    assert staged.count(shared) == 1
    app = doc["groups"]["linux-appimage"]
    for a in app["artifacts"]:
        a["build_artifact"] = "snap-sources"
        if a["role"] != "source":
            a["build_artifact"] = "appimage"
    (dl / "appimage").mkdir()
    for a in app["artifacts"]:
        if a["role"] != "source":
            (dl / "appimage" / a["file"]).write_bytes(b"")
            a["sha256"], a["size"] = sha(b""), 0
    staged = RM.stage(doc, ["snap", "linux-appimage"], dl, tmp_path / "p2")
    assert staged.count(shared) == 1 and (tmp_path / "p2" / shared).is_file()
    doc2, _ = two_groups(snapcase, other_sha=INV.sha256_file(snapcase["files"] / shared))
    assert RM.name_problems(doc2["groups"]) == []


def test_a_second_publication_does_not_reupload_a_source_file_already_on_the_release(snapcase, tmp_path):
    doc, shared = two_groups(snapcase)
    mpath = tmp_path / "m.json"
    mpath.write_text(json.dumps(doc))
    publish = tmp_path / "publish"
    shutil.copytree(snapcase["files"], publish)
    digest = "sha256:" + INV.sha256_file(publish / shared)
    before = {"prerelease": True, "draft": False, "assets": [{"name": shared, "digest": digest}, {"name": "App_amd64.AppImage", "digest": "sha256:" + "a" * 64}]}
    assert RM.already_published(before, doc, ["snap"], publish) == [shared]
    assert RM.existing_problems(before, [p.name for p in publish.iterdir()], [shared]) == []
    bpath = tmp_path / "before.json"
    bpath.write_text(json.dumps(before))
    base = ["existing", "--before", str(bpath), "--publish", str(publish), "--channel", "github-prerelease"]
    assert RM.main(base) == 1, "without the manifest the name is a replacement"
    assert RM.main(base + ["--manifest", str(mpath), "--groups", "snap"]) == 1, "the file must be set aside, or the upload would fail on it"
    assert RM.main(base + ["--manifest", str(mpath), "--groups", "snap", "--set-aside", str(tmp_path / "aside")]) == 0
    assert not (publish / shared).exists() and (tmp_path / "aside" / shared).is_file()

    shutil.move(str(tmp_path / "aside" / shared), str(publish / shared))
    before["assets"][0]["digest"] = "sha256:" + "f" * 64                       # other bytes under that name: a replacement, refused
    bpath.write_text(json.dumps(before))
    assert RM.already_published(before, doc, ["snap"], publish) == []
    assert RM.main(base + ["--manifest", str(mpath), "--groups", "snap", "--set-aside", str(tmp_path / "aside2")]) == 1
    assert (publish / shared).is_file()
    inv_name = "snap-inventory-amd64.json"                                     # same bytes, but not a source file: still a replacement
    before["assets"] = [{"name": inv_name, "digest": "sha256:" + INV.sha256_file(publish / inv_name)}]
    assert RM.already_published(before, doc, ["snap"], publish) == []


def test_release_publish_sets_aside_already_published_sources_before_the_scan():
    runs = [str(s.get("run", "")) for s in steps_of("release-publish.yml", "publish")]
    before = next(i for i, r in enumerate(runs) if "release_manifest.py existing" in r)
    scan = next(i for i, r in enumerate(runs) if "privacy_scan.py scan" in r)
    files = next(i for i, r in enumerate(runs) if "--files publish" in r and "validate" in r)
    verbatim = next(i for i, r in enumerate(runs) if "release_manifest.py verbatim-sources" in r)
    assert files < before < verbatim < scan
    assert '--set-aside "$RUNNER_TEMP/already-published"' in runs[before] and '--groups "$GROUPS"' in runs[before]
    assert '--set-aside "$RUNNER_TEMP/already-published"' in runs[verbatim], "verbatim-sources accepts exactly what existing set aside"


# ── review fixes: snap-railsapps (B1 build_only, B2 exactly the two snaps) ─────────────────────────────────────────────────────────

def snap_wf():
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "snap-railsapps.yml").read_text())
    return doc, doc[True if True in doc else "on"]["workflow_dispatch"]["inputs"]


def test_a_build_only_run_has_no_publish_job_and_still_mirrors_the_sources():
    doc, inputs = snap_wf()
    assert inputs["build_only"]["type"] == "boolean" and inputs["build_only"]["default"] is False
    jobs = doc["jobs"]
    assert "!inputs.build_only" in jobs["publish"]["if"]
    assert "build_only" not in str(jobs["build"].get("if")) and "build_only" not in str(jobs["snap-sources"].get("if"))
    assert jobs["snap-sources"]["needs"] == "build"
    check = jobs["build"]["steps"][0]["run"]
    assert 'WANT="BUILD $TAG ONLY"' in check and 'WANT="PUBLISH $TAG TO CANDIDATE DESPITE SNAP-D1"' in check
    text = (ROOT / ".github" / "workflows" / "snap-railsapps.yml").read_text()
    order = [text.index(s) for s in ("snap-railsapps with build_only=true", "qualify the snap group", "release-publish with groups=snap", "from_run=<the run of step 1>")]
    assert order == sorted(order)


def test_the_publish_job_condition_for_each_kind_of_run():
    doc, _ = snap_wf()
    cond = doc["jobs"]["publish"]["if"].strip()
    assert cond.startswith("${{") and cond.endswith("}}")
    expr = cond[3:-2].replace("!cancelled()", "(not cancelled)").replace("!inputs.build_only", "(not build_only)")
    expr = expr.replace("&&", " and ").replace("||", " or ").replace("needs.build.result", "result").replace("inputs.from_run", "from_run").replace("'", '"')

    def runs(build_only, from_run, result, cancelled=False):
        return eval(expr, {}, {"cancelled": cancelled, "build_only": build_only, "from_run": from_run, "result": result})   # noqa: S307 - our own workflow text
    assert runs(False, "", "success") is True
    assert runs(False, "123", "skipped") is True
    assert runs(True, "", "success") is False
    assert runs(True, "123", "skipped") is False
    assert runs(False, "", "failure") is False
    assert runs(False, "", "skipped") is False
    assert runs(False, "", "success", cancelled=True) is False


def test_the_publish_job_downloads_exactly_the_two_snaps():
    doc, _ = snap_wf()
    dls = [s for s in doc["jobs"]["publish"]["steps"] if str(s.get("uses", "")).startswith("actions/download-artifact@")]
    assert [s["with"].get("name") for s in dls] == ["snap-amd64", "snap-arm64"]
    assert all("pattern" not in s["with"] and s["with"]["path"] == "snaps" and "merge-multiple" not in s["with"] for s in dls)
    runs = [str(s.get("run", "")) for s in doc["jobs"]["publish"]["steps"]]
    assert next(r for r in runs if "privacy_scan.py scan" in r).count("snaps") >= 1


# ── review fixes: M1, M3, m1, m2 ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_hand_staged_dmg_is_staged_by_the_command_that_runs_the_source_gate():
    text = (ROOT / "packaging" / "signing" / "SIGNING-PROCEDURE-R0PRIME.md").read_text()
    section = text[text.index("### Publishing what was signed"):text.index("### REQUIRED at the next real signing run")]
    assert 'privacy_scan.py stage --source-manifest "packaging/release/manifests/$TAG.json" --source-groups macos-dmg --into "$BASE/upload"' in section


def stage_cmd(tmp_path, *args):
    """privacy_scan.py stage for a prerelease: the release-state gate (packaging/release_state.py) and the source gate both run."""
    tool = [sys.executable, "-I", str(ROOT / "scripts" / "release" / "privacy_scan.py"), "stage", "--channel", "github-prerelease", "--into", str(tmp_path / "upload")]
    return subprocess.run([*tool, *map(str, args)], capture_output=True, text=True, cwd=tmp_path)


def rc_licenses(**kw) -> dict:
    """A Licenses folder of a release candidate: the source offer and notices, and the About record that names its release state."""
    from .test_release_state import _raw, _record
    return dict(licenses(**kw), **{"usr/lib/Agentic Apps R0-prime/Licenses/about.json": _raw(_record("release-candidate"))})


def test_privacy_stage_refuses_an_installer_without_a_passing_source_gate(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    deb = make_deb(src / "App_amd64.deb", rc_licenses())
    notes = src / "notes.md"
    notes.write_text("release notes\n")
    m = tmp_path / "m.json"

    def manifest(sha, missing=None):
        g = {"status": "qualified", "source": {"commit": COMMIT}, "artifacts": [{"file": deb.name, "role": "installer", "sha256": sha}]}
        m.write_text(json.dumps({"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"linux-deb": g}}))
    manifest(INV.sha256_file(deb))
    q = stage_cmd(tmp_path, notes, deb)
    assert q.returncode == 1 and "name the release manifest" in q.stderr and "nothing was staged" in q.stdout and not (tmp_path / "upload").exists()
    q = stage_cmd(tmp_path, "--source-manifest", m, "--source-groups", "linux-deb", notes, deb)
    assert q.returncode == 0, q.stdout + q.stderr
    assert sorted(p.name for p in (tmp_path / "upload").iterdir()) == ["App_amd64.deb", "notes.md"]
    shutil.rmtree(tmp_path / "upload")
    manifest("0" * 64)
    q = stage_cmd(tmp_path, "--source-manifest", m, "--source-groups", "linux-deb", notes, deb)
    assert q.returncode == 1 and "not an installer of linux-deb with this sha256" in q.stderr and not (tmp_path / "upload").exists()
    make_deb(deb, rc_licenses(missing=[{"name": "libfoo", "version": "1"}]))
    manifest(INV.sha256_file(deb))
    q = stage_cmd(tmp_path, "--source-manifest", m, "--source-groups", "linux-deb", notes, deb)
    assert q.returncode == 1 and "without their licence text: libfoo 1" in q.stderr and not (tmp_path / "upload").exists()
    q = stage_cmd(tmp_path, "--source-manifest", m, "--source-groups", "windows", notes, deb)
    assert q.returncode == 1 and "has no group" in q.stderr
    q = stage_cmd(tmp_path, notes)                                                   # no installer: nothing to check
    assert q.returncode == 0, q.stdout + q.stderr


def test_source_check_refuses_an_installer_with_another_role(tmp_path):
    files = tmp_path / "f"
    files.mkdir()
    deb = make_deb(files / "App_amd64.deb", licenses())
    m = tmp_path / "m.json"
    g = {"status": "qualified", "source": {"commit": COMMIT}, "artifacts": [{"file": deb.name, "role": "installer", "sha256": INV.sha256_file(deb)}]}
    m.write_text(json.dumps({"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"linux-deb": g}}))
    assert RM.main(["source-check", "--manifest", str(m), "--groups", "linux-deb", "--files", str(files)]) == 0
    g["artifacts"][0]["role"] = "evidence"
    m.write_text(json.dumps({"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"linux-deb": g}}))
    assert RM.main(["source-check", "--manifest", str(m), "--groups", "linux-deb", "--files", str(files)]) == 1


def test_the_snap_groups_missing_freeze_pin_is_named_in_the_step_titles():
    names = [s.get("name", "") for s in steps_of("release-publish.yml", "publish")]
    assert any("every group but snap, which has no freeze pin" in n for n in names)
    assert any("snap, not frozen - the manifest's snap commit" in n for n in names)
    assert not any(n.endswith("at the group's reviewed, frozen commit") for n in names)


def test_an_unknown_runtime_pin_kind_or_an_empty_package_fails_closed(monkeypatch):
    tools = copy.deepcopy(INV.load_tools())
    entry = next(iter(tools["kinds"]["appimage"]["runtime"]["type2_runtime_commits"].values()))
    entry["sources"][0]["kind"] = "torrent"
    name = entry["sources"][0]["name"]
    pkg = {"source": "type2-runtime", "version": "x", "origin": "appimage-runtime", "files": [{"name": name, "sha256": "0" * 64}]}
    assert any("unknown source kind 'torrent'" in p and "fails closed" in p for p in SRC.anchor_problems(pkg, tools))
    assert SRC.anchor_problems(dict(pkg, files=[]), tools) == ["type2-runtime x: no files to check"]


def test_the_privacy_watch_survives_an_index_it_cannot_check(tmp_path, monkeypatch):
    publish = _load("publish_for_gate_m2", ROOT / "scripts" / "release" / "publish.py")
    monkeypatch.setitem(sys.modules, "source_gate", G)
    rel = {"assets": [{"name": "x-sources-index.json", "browser_download_url": (tmp_path / "missing.json").as_uri()}]}
    assert publish.verified_upstream_sources(rel, tmp_path) == ({}, {}, set(), []), "an unreadable .json is not an index: it is scanned"
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{")
    assert publish.verified_upstream_sources({"assets": [{"name": "x.json", "browser_download_url": bad_json.as_uri()}]}, tmp_path)[0] == {}
    monkeypatch.setattr(G.SRC, "verified_sha256s", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("launchpad down")))
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"schema": SRC.SCHEMA, "packages": [{"files": [{"asset": "a.tar.xz", "sha256": "ab" * 32}]}]}))
    good, listed, idx, probs = publish.verified_upstream_sources({"assets": [{"name": "i.json", "browser_download_url": ok.as_uri()}, {"name": "a.tar.xz"}]}, tmp_path)
    assert good == {} and listed == {"a.tar.xz": "i.json"} and "RuntimeError: launchpad down" in probs[0]


# ── second review: two publications sharing a source file; an installer published under another name ────────────────────────────────

def test_the_real_two_run_sequence_appimage_then_snap_with_a_shared_source(snapcase, tmp_path, monkeypatch, capsys):
    """Run 1 publishes linux-appimage (with a source file the snap also needs); run 2 publishes snap: existing sets the shared file aside, the source
    gate (validate --files) counted it, verbatim-sources accepts it as set aside, and the scan list and the upload hold only the new files."""
    doc, shared = two_groups(snapcase)
    m = tmp_path / "m.json"
    m.write_text(json.dumps(doc))
    orig = G.SRC.verified_sha256s
    monkeypatch.setattr(G.SRC, "verified_sha256s", lambda index, *a, **k: orig(index, get_json=snapcase["get_json"]))
    monkeypatch.setitem(sys.modules, "source_gate", G)
    # run 1: the AppImage group's files went up (only its shared source file matters here)
    release = {"prerelease": True, "draft": False, "assets": [{"name": shared, "digest": "sha256:" + INV.sha256_file(snapcase["files"] / shared)},
                                                                {"name": "release-manifest.linux-appimage.json", "digest": "sha256:" + "a" * 64}]}
    before = tmp_path / "before.json"
    before.write_text(json.dumps(release))
    # run 2: the snap group, staged in full; the source gate runs on the full set first
    publish = tmp_path / "publish"
    shutil.copytree(snapcase["files"], publish)
    assert G.bundle_problems("snap", doc["groups"]["snap"], publish) == []
    aside = tmp_path / "already-published"
    capsys.readouterr()
    assert RM.main(["existing", "--before", str(before), "--publish", str(publish), "--channel", "github-prerelease", "--manifest", str(m), "--groups", "snap",
                    "--set-aside", str(aside)]) == 0
    assert not (publish / shared).exists()
    capsys.readouterr()
    assert RM.main(["verbatim-sources", "--manifest", str(m), "--groups", "snap", "--files", str(publish)]) == 1, "without --set-aside it is missing"
    assert "not staged with the manifest's sha256" in capsys.readouterr().err
    assert RM.main(["verbatim-sources", "--manifest", str(m), "--groups", "snap", "--files", str(publish), "--set-aside", str(aside)]) == 0
    listed = capsys.readouterr().out.split()
    want = sorted(a["file"] for a in doc["groups"]["snap"]["artifacts"] if a["role"] == "source" and a["file"] != shared)
    assert listed == want and shared not in listed
    (aside / shared).write_bytes(b"tampered")                                   # set aside, but not those bytes: refused
    assert RM.main(["verbatim-sources", "--manifest", str(m), "--groups", "snap", "--files", str(publish), "--set-aside", str(aside)]) == 1
    # what the scan reads and what is uploaded: the new files only; Gate 5 after sees exactly those as new
    scanned = sorted(INV.sha256_file(p) for p in publish.iterdir())
    after = {"prerelease": True, "body": "n", "assets": release["assets"] + [{"name": p.name, "digest": "sha256:" + INV.sha256_file(p)} for p in publish.iterdir()]}
    assert RM.published_problems(scanned, release, after, "n") == []


def test_an_installer_published_under_another_name_is_refused():
    g = {"artifacts": [{"file": "notes.txt", "asset": "App_amd64.AppImage", "role": "evidence"}]}
    assert G.installer_suffix_problems("linux-appimage", g) == [
        "linux-appimage/App_amd64.AppImage: named like an installer but its role is 'evidence': an installer is published only with role installer"]
    g = {"artifacts": [{"file": "App 1.dmg", "role": "evidence"}]}                 # file and asset name differ only by the space: reported once each
    assert len(G.installer_suffix_problems("macos-dmg", g)) == 2


def test_the_header_says_a_half_finished_or_rebuilt_group_cannot_simply_be_rerun():
    head = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text().split("\nname:")[0]
    assert "cannot simply be re-run" in head and "rebuilt snap" in head and "owner's decision" in head


# ── third review: installers recognised by their bytes and their sha256; publish.py runs the same gate ─────────────────────────────

PS = _load("privacy_scan_for_gate", ROOT / "scripts" / "release" / "privacy_scan.py")


def test_installers_are_recognised_by_their_bytes(tmp_path):
    import zipfile as zf

    def f(name, data):
        p = tmp_path / name
        p.write_bytes(data)
        return p
    pe = bytearray(256)
    pe[:2], pe[60:64], pe[128:132] = b"MZ", (128).to_bytes(4, "little"), b"PE\x00\x00"
    elf = bytearray(b"\x7fELF\x02\x01\x01\x00AI\x02" + b"\x00" * 100)
    msix = tmp_path / "m.bin"
    with zf.ZipFile(msix, "w") as z:
        z.writestr("AppxManifest.xml", "<x/>")
    plain_zip = tmp_path / "p.bin"
    with zf.ZipFile(plain_zip, "w") as z:
        z.writestr("readme.txt", "x")
    yes = [make_deb(tmp_path / "a.bin", licenses()), f("b.bin", b"\xed\xab\xee\xdb" + b"\x00" * 90), f("c.bin", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 90),
           f("d.bin", bytes(pe)), f("e.bin", b"xar!" + b"\x00" * 90), f("g.bin", b"hsqs" + b"\x00" * 90), f("h.bin", bytes(elf)),
           f("i.bin", b"\x00" * 1000 + b"koly" + b"\x00" * 508), msix]
    no = [f("n1.txt", b"MZ is a postal code\n" * 10), f("n2.bin", b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 100), plain_zip, f("n3.txt", b"koly")]
    assert [p.name for p in yes if not PS.installer_by_content(p)] == []
    assert [p.name for p in no if PS.installer_by_content(p)] == []


def test_privacy_stage_refuses_an_installer_under_another_name(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    deb = make_deb(src / "App_amd64.deb", rc_licenses())
    m = tmp_path / "m.json"
    g = {"status": "qualified", "source": {"commit": COMMIT}, "artifacts": [{"file": deb.name, "role": "installer", "sha256": INV.sha256_file(deb)}]}
    m.write_text(json.dumps({"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"linux-deb": g, "macos-dmg": {"artifacts": []}}}))
    q = stage_cmd(tmp_path, f"App.deb.bin={deb}")
    assert q.returncode == 1 and "name the release manifest" in q.stderr and not (tmp_path / "upload").exists()
    q = stage_cmd(tmp_path, "--source-manifest", m, "--source-groups", "linux-deb", f"App.deb.bin={deb}")
    assert q.returncode == 1 and "App.deb.bin: the manifest's installer App_amd64.deb staged under another name" in q.stderr
    q = stage_cmd(tmp_path, "--source-manifest", m, "--source-groups", "macos-dmg", f"notes.txt={deb}")   # another group named: still refused
    assert q.returncode == 1 and "staged under another name" in q.stderr and not (tmp_path / "upload").exists()


def test_publish_github_runs_the_source_gate_before_anything_is_sent(tmp_path):
    from .test_publish_command import World, create
    w = World(tmp_path)
    deb = make_deb(w.file("App_amd64.deb", b""), licenses())
    m = tmp_path / "m.json"

    def manifest(d):
        g = {"status": "qualified", "source": {"commit": COMMIT}, "artifacts": [{"file": "App_amd64.deb", "role": "installer", "sha256": INV.sha256_file(d)}]}
        m.write_text(json.dumps({"schema": RM.SCHEMA, "release_tag": "v9.9.9", "groups": {"linux-deb": g}}))
    manifest(deb)
    q = create(w, str(deb))
    assert q.returncode == 1 and "name the release manifest" in q.stderr and "nothing was sent" in q.stderr and w.changes() == []
    q = create(w, f"App.bin={deb}", extra=("--source-manifest", str(m), "--source-groups", "linux-deb"))
    assert q.returncode == 1 and "staged under another name" in q.stderr and w.changes() == []
    bad = make_deb(w.file("App_amd64.deb", b""), licenses(partial=True))
    manifest(bad)
    q = create(w, str(bad), extra=("--source-manifest", str(m), "--source-groups", "linux-deb"))
    assert q.returncode == 1 and "SOURCE-OFFER.md.partial ships" in q.stderr and w.changes() == []
    manifest(deb)
    q = create(w, str(deb), extra=("--source-manifest", str(m), "--source-groups", "linux-deb"))
    assert q.returncode == 0, q.stdout + q.stderr
    assert [a["name"] for a in w.doc["releases"]["v9.9.9"]["assets"]] == ["App_amd64.deb"]


# ── Gate 6 on a run that stages no installer (group snap alone) ─────────────────────────────────────────────────────────────────────

def test_gate6_a_snap_only_staged_set_has_no_installer_and_passes(snapcase, tmp_path, capsys):
    doc = {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"snap": snapcase["group"]}}
    publish = tmp_path / "publish"
    shutil.copytree(snapcase["files"], publish)
    (publish / "release-manifest.snap.json").write_text("{}")
    assert RM.staged_installers(doc, ["snap"], publish) == ([], [])
    m = tmp_path / "m.json"
    m.write_text(json.dumps(doc))
    capsys.readouterr()
    assert RM.main(["installers", "--manifest", str(m), "--groups", "snap", "--files", str(publish)]) == 0
    assert capsys.readouterr().out == ""


def test_gate6_a_mixed_set_still_lists_its_installers_for_the_state_check(snapcase, tmp_path):
    doc, _ = two_groups(snapcase)
    publish = tmp_path / "publish"
    shutil.copytree(snapcase["files"], publish)
    for a in doc["groups"]["linux-appimage"]["artifacts"]:
        if a["role"] == "installer":
            (publish / a["file"]).write_bytes(b"\x7fELF\x02\x01\x01\x00AI\x02" + b"\x00" * 64)
    paths, probs = RM.staged_installers(doc, ["snap", "linux-appimage"], publish)
    assert probs == [] and sorted(Path(p).name for p in paths) == ["railsapps_0.1.12_amd64.AppImage", "railsapps_0.1.12_arm64.AppImage"]


@pytest.mark.parametrize("name,how", [("notes.bin", "bytes"), ("Extra_amd64.AppImage", "name"), ("App.deb.zip", "name"), ("about.json", "name")])
def test_gate6_an_installer_the_manifest_does_not_list_is_refused_in_a_snap_only_set(snapcase, tmp_path, name, how):
    doc = {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"snap": snapcase["group"]}}
    publish = tmp_path / "publish"
    shutil.copytree(snapcase["files"], publish)
    data = make_deb(tmp_path / "x.deb", licenses()).read_bytes() if how == "bytes" else b"{}"
    (publish / name).write_bytes(data)
    paths, probs = RM.staged_installers(doc, ["snap"], publish)
    assert paths == [] and probs == [f"{name}: an installer (by its name or its bytes) that the manifest does not list with role installer for snap"]


def test_gate6_signing_evidence_without_an_installer_is_refused(snapcase, tmp_path):
    doc = {"schema": RM.SCHEMA, "release_tag": "r0prime-v0.1.13", "groups": {"snap": snapcase["group"]}}
    publish = tmp_path / "publish"
    shutil.copytree(snapcase["files"], publish)
    (publish / "EVIDENCE-windows.txt").write_text("PRIVATE-CANDIDATE signing\n")
    assert RM.staged_installers(doc, ["snap"], publish)[1] == ["EVIDENCE-windows.txt: signing evidence, but no installer is staged"]


def test_gate6_reads_the_state_of_every_staged_file_whenever_an_installer_is_staged(tmp_path):
    run = next(str(s["run"]) for s in steps_of("release-publish.yml", "publish") if 'packaging/release_state.py check --channel "$CHANNEL"' in str(s.get("run", "")))
    assert 'release_manifest.py installers --manifest "packaging/release/manifests/$TAG.json" --groups "$GROUPS" --files publish' in run
    lines = [ln.strip() for ln in run.splitlines()]
    assert lines[lines.index('if [ -s "$RUNNER_TEMP/installers.txt" ]; then') + 1] == 'python3 -I packaging/release_state.py check --channel "$CHANNEL" publish/*'
    assert "||" not in run
    # the shell logic itself, with stand-ins for the two tools
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "python3").write_text('#!/bin/sh\ncase "$*" in *"release_manifest.py installers"*) printf "%s" "$FAKE_INSTALLERS"; exit "${FAKE_RC:-0}";; '
                                  '*"release_state.py check"*) echo STATE-CHECKED; exit "${FAKE_STATE_RC:-0}";; esac\n')
    (bin_ / "python3").chmod(0o755)
    (tmp_path / "publish").mkdir()
    (tmp_path / "publish" / "a").write_text("x")

    def sh(**env):
        return subprocess.run(["bash", "-e", "-c", run], cwd=tmp_path, capture_output=True, text=True,
                              env={"PATH": f"{bin_}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path), "TAG": "t", "GROUPS": "snap", **env})
    q = sh(FAKE_INSTALLERS="")
    assert q.returncode == 0 and "STATE-CHECKED" not in q.stdout and "no installer is staged" in q.stdout
    q = sh(FAKE_INSTALLERS="publish/App.AppImage\n")
    assert q.returncode == 0 and "STATE-CHECKED" in q.stdout
    assert sh(FAKE_INSTALLERS="publish/App.AppImage\n", FAKE_STATE_RC="3").returncode == 3
    assert sh(FAKE_INSTALLERS="", FAKE_RC="1").returncode == 1
