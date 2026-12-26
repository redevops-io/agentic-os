"""The 0.1.11 Linux sources backfill (owner ruling 2026-12-25): the plan, the driver (scripts/release/backfill_linux_sources.py), the
archive resolver (packaging/sbom/ubuntu_archive.py) and the guards of .github/workflows/backfill-linux-sources.yml. No network."""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging" / "sbom"))
import ubuntu_archive as A  # noqa: E402

_spec = importlib.util.spec_from_file_location("backfill_linux_sources", ROOT / "scripts/release/backfill_linux_sources.py")
B = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(B)

PLAN = ROOT / "packaging/release/backfill/r0prime-v0.1.12-linux-sources.json"
WF = ROOT / ".github/workflows/backfill-linux-sources.yml"


def _plan(tmp_path, **over):
    p = json.loads(PLAN.read_text(encoding="utf-8"))
    p.update(over)
    f = tmp_path / "plan.json"
    f.write_text(json.dumps(p), encoding="utf-8")
    return f


# -- the plan --------------------------------------------------------------------------------------------------------------------------

def test_the_plan_names_every_published_linux_bundle_of_0_1_11_with_its_digest():
    plan = B.load_plan(PLAN)
    assert plan["release_tag"] == "r0prime-v0.1.12" and plan["version"] == "0.1.11"
    got = {(a["kind"], a["arch"]) for a in plan["artifacts"]}
    assert got == {("appimage", "amd64"), ("appimage", "arm64"), ("snap", "amd64"), ("snap", "arm64")}
    for a in plan["artifacts"]:
        assert "0.1.11" in a["name"] and "0.1.11" in a["inventory_asset"]
        datetime.fromisoformat(a["built_before"])
        if a["kind"] == "snap":
            assert len(a["sha3_384"]) == 96 and a["url"].startswith("https://api.snapcraft.io/") and a["first_party_by_path"] is True
        else:
            assert a["from"] == "release-asset"
    assert set(plan["debs"]) == {"amd64", "arm64"}


def test_a_plan_with_clashing_asset_names_is_refused(tmp_path):
    p = json.loads(PLAN.read_text(encoding="utf-8"))
    p["artifacts"][1]["inventory_asset"] = p["artifacts"][0]["inventory_asset"]
    f = tmp_path / "p.json"
    f.write_text(json.dumps(p))
    with pytest.raises(B.Refused):
        B.load_plan(f)


# -- fetch -----------------------------------------------------------------------------------------------------------------------------

def _tiny_plan(tmp_path, blobs):
    plan = {"schema": B.SCHEMA, "repository": "o/r", "release_tag": "t1", "version": "9", "index_asset": "idx.json",
            "debs": {"amd64": {"asset": "app_9_amd64.deb", "sha256": hashlib.sha256(blobs["deb"]).hexdigest(), "size": len(blobs["deb"])}},
            "artifacts": [{"name": "app_9.snap", "kind": "snap", "arch": "amd64", "from": "snap-store", "url": "https://api.snapcraft.io/x.snap",
                           "sha256": hashlib.sha256(blobs["snap"]).hexdigest(), "sha3_384": hashlib.sha3_384(blobs["snap"]).hexdigest(),
                           "size": len(blobs["snap"]), "built_before": "2026-01-01T00:00:00+00:00", "inventory_asset": "inv-9.json"}]}
    return plan


def test_fetch_keeps_only_the_published_bytes(tmp_path):
    blobs = {"deb": b"deb-bytes", "snap": b"snap-bytes"}
    plan = _tiny_plan(tmp_path, blobs)
    urls = []

    def dl(url):
        urls.append(url)
        return blobs["deb"] if url.endswith(".deb") else blobs["snap"]
    got = B.fetch(plan, "amd64", tmp_path / "o", dl)
    assert [p.name for p in got] == ["app_9_amd64.deb", "app_9.snap"]
    assert urls[0] == "https://github.com/o/r/releases/download/t1/app_9_amd64.deb"
    with pytest.raises(B.Refused, match="sha256 or size"):
        B.fetch(plan, "amd64", tmp_path / "o2", lambda url: b"other")
    plan["artifacts"][0]["sha3_384"] = "0" * 96
    with pytest.raises(B.Refused, match="sha3-384"):
        B.fetch(plan, "amd64", tmp_path / "o3", dl)


def test_downloads_come_only_from_where_the_files_were_published():
    with pytest.raises(B.Refused):
        B._download("https://example.org/railsapps.snap")


# -- stage, upload plan, published check -----------------------------------------------------------------------------------------------

def _staged(tmp_path, files):
    d = tmp_path / "publish"
    d.mkdir()
    for n, b in files.items():
        (d / n).write_bytes(b)
    return d


def _jsonl(tmp_path, name, assets):
    f = tmp_path / name
    f.write_text("".join(json.dumps({"name": n, "digest": "sha256:" + hashlib.sha256(b).hexdigest()}) + "\n" for n, b in assets.items()))
    return f


def test_upload_plan_adds_only_and_skips_identical_assets(tmp_path):
    plan = {"release_tag": "t1"}
    rel = tmp_path / "rel.json"
    rel.write_text(json.dumps({"tag_name": "t1", "draft": False, "id": 1}))
    staged = _staged(tmp_path, {"a.tar.xz": b"A", "b.dsc": b"B"})
    have = _jsonl(tmp_path, "have.jsonl", {"installer.AppImage": b"I", "a.tar.xz": b"A"})
    assert B.upload_plan(plan, rel, have, staged) == ["b.dsc"]
    clash = _jsonl(tmp_path, "clash.jsonl", {"a.tar.xz": b"other"})
    with pytest.raises(B.Refused, match="other bytes"):
        B.upload_plan(plan, rel, clash, staged)
    rel.write_text(json.dumps({"tag_name": "t2", "draft": False}))
    with pytest.raises(B.Refused):
        B.upload_plan(plan, rel, have, staged)
    rel.write_text("")
    with pytest.raises(B.Refused, match="does not exist"):
        B.upload_plan(plan, rel, have, staged)


def test_published_check_sees_a_changed_missing_or_extra_asset(tmp_path):
    staged = _staged(tmp_path, {"a.tar.xz": b"A"})
    before = _jsonl(tmp_path, "b.jsonl", {"installer.AppImage": b"I"})
    good = _jsonl(tmp_path, "g.jsonl", {"installer.AppImage": b"I", "a.tar.xz": b"A"})
    assert B.published_problems({}, before, good, staged) == []
    assert B.published_problems({}, before, _jsonl(tmp_path, "m.jsonl", {"installer.AppImage": b"I"}), staged)
    assert B.published_problems({}, before, _jsonl(tmp_path, "c.jsonl", {"installer.AppImage": b"X", "a.tar.xz": b"A"}), staged)
    assert B.published_problems({}, before, _jsonl(tmp_path, "e.jsonl", {"installer.AppImage": b"I", "a.tar.xz": b"A", "z": b"Z"}), staged)


def test_stage_refuses_an_inventory_with_unresolved_files_or_of_another_file(tmp_path):
    blobs = {"deb": b"d", "snap": b"s"}
    plan = _tiny_plan(tmp_path, blobs)
    inv_dir = tmp_path / "inv"
    inv_dir.mkdir()
    inv = {"schema": B.L.SCHEMA, "artifact": {"sha256": plan["artifacts"][0]["sha256"]}, "unresolved": ["usr/lib/x.so"]}
    (inv_dir / "inv-9.json").write_text(json.dumps(inv))
    with pytest.raises(B.Refused, match="not attributed"):
        B.stage(plan, inv_dir, tmp_path, tmp_path / "s1")
    inv["unresolved"], inv["artifact"]["sha256"] = [], "0" * 64
    (inv_dir / "inv-9.json").write_text(json.dumps(inv))
    with pytest.raises(B.Refused, match="not the inventory"):
        B.stage(plan, inv_dir, tmp_path, tmp_path / "s2")


# -- the archive resolver --------------------------------------------------------------------------------------------------------------

def test_changelog_hints_read_the_first_entry(tmp_path):
    d = tmp_path / "usr/share/doc/libfoo1"
    d.mkdir(parents=True)
    (d / "changelog.Debian.gz").write_bytes(gzip.compress(b"foo (1.2-3ubuntu0.1) noble-security; urgency=medium\n\n  * x\n"))
    assert A.changelog_hints(tmp_path) == {"libfoo1": "1.2-3ubuntu0.1"}


def test_binary_publications_are_those_before_the_bundle_newest_first():
    entries = [
        {"binary_package_name": "libfoo1", "binary_package_version": "1.2-3", "pocket": "Release", "date_published": "2024-04-01T00:00:00Z",
         "source_package_name": "foo", "source_package_version": "1.2-3", "self_link": "s1"},
        {"binary_package_name": "libfoo1", "binary_package_version": "1.2-3ubuntu0.1", "pocket": "Security", "date_published": "2025-06-01T00:00:00Z",
         "source_package_name": "foo", "source_package_version": "1.2-3ubuntu0.1", "self_link": "s2"},
        {"binary_package_name": "libfoo1", "binary_package_version": "1.2-3ubuntu0.2", "pocket": "Updates", "date_published": "2027-01-01T00:00:00Z",
         "source_package_name": "foo", "source_package_version": "1.2-3ubuntu0.2", "self_link": "s3"},
        {"binary_package_name": "libfoo1", "binary_package_version": "1.3-1", "pocket": "Proposed", "date_published": "2025-07-01T00:00:00Z",
         "source_package_name": "foo", "source_package_version": "1.3-1", "self_link": "s4"},
    ]
    got = A.binary_publications("libfoo1", "amd64", datetime(2026, 12, 16, tzinfo=timezone.utc), lambda url: {"entries": entries})
    assert [g["version"] for g in got] == ["1.2-3ubuntu0.1", "1.2-3"]


def test_a_downloaded_deb_must_be_the_bytes_of_its_publishing_record(tmp_path):
    pub = {"self_link": "https://api.launchpad.net/1.0/ubuntu/+archive/primary/+binarypub/1"}
    meta = [{"url": "https://launchpad.net/x/libfoo1_1.0_amd64.deb", "sha256": hashlib.sha256(b"good").hexdigest()}]
    seen = []

    def gj(url):
        seen.append(url)
        return meta
    assert A.download_deb(pub, tmp_path, lambda url: b"good", gj).read_bytes() == b"good"
    assert "/devel/" in seen[0]
    (tmp_path / "x").mkdir()
    with pytest.raises(A.L.Refused):
        A.download_deb(pub, tmp_path / "x", lambda url: b"bad", gj)


def test_contents_names_come_only_from_the_archive_hosts():
    with pytest.raises(A.L.Refused):
        A._get_index("http://example.org/Contents-amd64.gz")
    data = gzip.compress(b"usr/lib/x86_64-linux-gnu/libfoo.so.1    libs/libfoo1,libs/libfoo-dev\nusr/bin/zz  utils/zz\n")
    got = A.contents_names("amd64", set(), {"libfoo.so.1"}, lambda url: data)
    assert got == {"usr/lib/x86_64-linux-gnu/libfoo.so.1": {"libfoo1", "libfoo-dev"}}


# -- the workflow's guards (its PUBLISH_ALLOWED_WORKFLOWS entry lifts the generic check, so these hold it) -------------------------------

def _wf():
    return yaml.safe_load(WF.read_text(encoding="utf-8"))


def test_the_workflow_is_dispatch_only_read_only_by_default_and_only_publish_writes():
    doc = _wf()
    assert set(doc.get(True, doc.get("on"))) == {"workflow_dispatch"}
    assert doc["permissions"] == {"contents": "read"}
    assert list(doc["jobs"]) == ["inventory", "sources", "publish"]
    for name, job in doc["jobs"].items():
        assert "if" not in job and "continue-on-error" not in job, name
        for s in job["steps"]:
            assert "if" not in s and not s.get("continue-on-error"), (name, s.get("name"))
            if str(s.get("uses", "")).startswith("actions/checkout@"):
                assert s["with"]["persist-credentials"] is False and "ref" not in s["with"]
        if name != "publish":
            assert "permissions" not in job and "environment" not in job
    pub = doc["jobs"]["publish"]
    assert pub["needs"] == "sources" and pub["environment"] == "release" and pub["permissions"] == {"contents": "write"}
    text = WF.read_text(encoding="utf-8")
    assert "secrets." not in text


@pytest.mark.parametrize("ref,confirm,passes", [
    ("refs/heads/main", "PUBLISH SOURCES TO r0prime-v0.1.12", True),
    ("refs/heads/lic/backfill-0111-sources", "PUBLISH SOURCES TO r0prime-v0.1.12", False),
    ("refs/tags/r0prime-v0.1.12", "PUBLISH SOURCES TO r0prime-v0.1.12", False),
    ("refs/heads/main", "PUBLISH SOURCES TO r0prime-v0.1.11", False),
    ("refs/heads/main", "", False),
])
def test_the_publish_jobs_first_real_step_refuses_a_dry_run_or_another_ref(ref, confirm, passes, tmp_path):
    steps = _wf()["jobs"]["publish"]["steps"]
    assert str(steps[0].get("uses", "")).startswith("actions/checkout@")
    script = steps[1]["run"]
    env = {"PATH": "/usr/bin:/bin", "GITHUB_REF": ref, "CONFIRM": confirm, "PLAN": str(PLAN), "GITHUB_ENV": str(tmp_path / "env")}
    q = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert (q.returncode == 0) is passes, (q.returncode, q.stdout, q.stderr)
    # nothing that writes to the release comes before this check
    assert not any("gh " in str(s.get("run", "")) for s in steps[:2])


def test_the_publish_job_uploads_only_the_planned_files_and_checks_the_release_afterwards():
    steps = _wf()["jobs"]["publish"]["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    plan_i = next(i for i, r in enumerate(runs) if "upload-plan" in r)
    up_i = next(i for i, r in enumerate(runs) if "gh release upload" in r)
    check_i = next(i for i, r in enumerate(runs) if "published-check" in r)
    assert plan_i < up_i < check_i == len(runs) - 1
    assert "todo.txt" in runs[up_i] and "--clobber" not in runs[up_i]
    assert sum("gh release" in r for r in runs) == 1


# -- the 0.1.11 arm64 dry run: linuxdeploy copies a real file under its soname link's name ----------------------------------------------

sys.path.insert(0, str(ROOT / "tests"))
from linux_bundle_fixtures import deb as _deb, elf as _elf  # noqa: E402


def test_a_soname_link_of_a_deb_is_a_candidate_for_the_real_file(tmp_path):
    lib = _elf(b"\x31" * 20, soname="libXau.so.6")
    d = _deb(tmp_path / "libxau6.deb", "libxau6", "1:1.0.9-1build6", {
        "usr/lib/aarch64-linux-gnu/libXau.so.6.0.0": lib, "usr/lib/aarch64-linux-gnu/libXau.so.6": ("link", "libXau.so.6.0.0")}, arch="arm64")
    idx = A.L.debs_index([d])
    e = {"path": "usr/lib/libXau.so.6", "sha256": "f" * 64, "build_id": "31" * 20, "elf": True}       # patchelf changed the bytes
    c, how = idx.match(e, True, allow_path_only=False)
    assert c is not None and c.pkg["package"] == "libxau6" and how == "build-id"


def test_a_version_is_taken_when_the_elf_files_it_ships_match_even_if_other_grouped_files_are_not_its(tmp_path):
    lib = _elf(b"\x32" * 20, soname="libfoo.so.1")
    good = _deb(tmp_path / "libfoo1_2.deb", "libfoo1", "2", {"usr/lib/x86_64-linux-gnu/libfoo.so.1": lib, "usr/share/foo/index.theme": b"theirs"})
    old = _deb(tmp_path / "libfoo1_1.deb", "libfoo1", "1", {"usr/lib/x86_64-linux-gnu/libfoo.so.1": _elf(b"\x33" * 20, soname="libfoo.so.1")})
    entries = [{"path": "usr/lib/libfoo.so.1", "type": "file", "sha256": hashlib.sha256(lib).hexdigest(), "build_id": "32" * 20, "elf": True, "size": len(lib), "mode": 0o644},
               {"path": "usr/share/icons/index.theme", "type": "file", "sha256": "e" * 64, "build_id": None, "size": 6, "mode": 0o644}]
    pubs = [{"version": "2", "source": "foo", "source_version": "2", "date": "2025-01-01", "self_link": "2"},
            {"version": "1", "source": "foo", "source_version": "1", "date": "2024-01-01", "self_link": "1"}]
    names = A.L.debs_index([good])
    A.binary_publications, saved = (lambda *a, **k: list(pubs)), A.binary_publications
    A.download_deb, saved_dl = (lambda pub, *a, **k: good if pub["version"] == "2" else old), A.download_deb
    try:
        idx = A.resolve(entries, "appimage", "amd64", ({}, {}, {}), A.L.load_tools(), datetime(2026, 1, 1, tzinfo=timezone.utc), names, {},
                        tmp_path / "c", log=lambda *_: None, get_index=lambda url: gzip.compress(b""))
    finally:
        A.binary_publications, A.download_deb = saved, saved_dl
    c, _ = idx.match(entries[0], True, allow_path_only=False)
    assert c is not None and c.pkg["version"] == "2"


def test_an_appimage_library_under_a_dev_packages_link_name_matches_the_runtime_packages_file(tmp_path):
    lib = _elf(b"\x34" * 20, soname="libpango-1.0.so.0")
    rt = _deb(tmp_path / "libpango.deb", "libpango-1.0-0", "1.52.1", {"usr/lib/aarch64-linux-gnu/libpango-1.0.so.0.5200.1": lib,
                                                                      "usr/lib/aarch64-linux-gnu/libpango-1.0.so.0": ("link", "libpango-1.0.so.0.5200.1")})
    idx = A.ArchiveIndex.of(A.L.debs_index([rt]))
    e = {"path": "usr/lib/libpango-1.0.so", "type": "file", "sha256": "f" * 64, "build_id": "34" * 20, "elf": True}   # the -dev link's name
    c, how = idx.match(e, True, allow_path_only=False)
    assert c is not None and c.pkg["package"] == "libpango-1.0-0" and how.startswith("build-id")
    assert idx.match(e, False, allow_path_only=False)[0] is None, "a snap keeps paths: no match by content alone"
    text = {"path": "usr/share/x/empty", "type": "file", "sha256": hashlib.sha256(b"").hexdigest(), "build_id": None}
    assert idx.match(text, True, allow_path_only=False)[0] is None, "not for a non-ELF file"


# -- the withdrawn 0.1.12 edge snaps (owner approval 2026-12-25): revisions 11 and 12 ----------------------------------------------------

EDGE = ROOT / "packaging/release/backfill/railsapps-0.1.12-edge-r11-r12-sources.json"
LABEL = "historical source-compliance release for withdrawn 0.1.12 edge test builds"


def test_the_edge_plan_maps_revision_11_to_amd64_and_12_to_arm64_with_the_published_digests():
    plan = B.load_plan(EDGE)
    tag = plan["release_tag"]
    assert not tag.startswith(("v", "r0prime-v", "apps-v")), "a tag release tooling could take for a supported release"
    assert LABEL in plan["label"].lower() and "not a supported binary release" in plan["label"]
    # the sha256 values snap-railsapps run 51369123057 logged before `snapcraft upload --release=edge` created revisions 11 and 12
    want = {11: ("amd64", "a28ee2c73a47360da19dd793e45ebe5a8f8100406a6797974f72fe79147ddb76"),
            12: ("arm64", "a85ec4c861a258dc5bc9874b602168dd80114d0dd90a32b8a04ec838e9993df1")}
    assert {a["revision"]: (a["arch"], a["sha256"]) for a in plan["artifacts"]} == want
    for a in plan["artifacts"]:
        assert a["kind"] == "snap" and a["from"] == "snap-store" and a["url"].endswith(f"_{a['revision']}.snap") and len(a["sha3_384"]) == 96
        assert f"r{a['revision']}-{a['arch']}" in a["inventory_asset"] and a["notices_asset"] and a["assertion_asset"]
        assert [e["path"] for e in a["embedded"]] == ["usr/bin/redevops-sidecar"]
    assert all(d["release"] == "r0prime-v0.1.12" for d in plan["debs"].values()), "the only published .debs whose install paths are used"
    apps = {s["name"]: s for s in plan["application_sources"]}
    assert apps["agentic-os"]["commit"] == "026d34e0a4bdf65551da72cccf4afd187017c3cf"
    assert all(s["url"].startswith("https://github.com/redevops-io/") for s in apps.values())
    for s in plan["component_sources"]:
        assert s["url"].startswith(tuple(f"https://{h}/" for h in B.COMPONENT_HOSTS)) and s["asset"].startswith(s["url"].rsplit("/", 1)[-1][:4])


def test_a_plan_with_sources_but_no_index_or_without_pins_is_refused(tmp_path):
    p = json.loads(EDGE.read_text(encoding="utf-8"))
    del p["app_sources_index"]
    f = tmp_path / "p.json"
    f.write_text(json.dumps(p))
    with pytest.raises(B.Refused, match="app_sources_index"):
        B.load_plan(f)
    p = json.loads(EDGE.read_text(encoding="utf-8"))
    p["application_sources"][0]["commit"] = "026d34e0"
    f.write_text(json.dumps(p))
    with pytest.raises(B.Refused, match="full commit"):
        B.load_plan(f)


def test_the_first_party_deb_may_come_from_another_release(tmp_path):
    blobs = {"deb": b"deb-bytes", "snap": b"snap-bytes"}
    plan = _tiny_plan(tmp_path, blobs)
    plan["debs"]["amd64"]["release"] = "older-tag"
    urls = []
    B.fetch(plan, "amd64", tmp_path / "o", lambda url, *a, **k: urls.append(url) or (blobs["deb"] if url.endswith(".deb") else blobs["snap"]))
    assert urls[0] == "https://github.com/o/r/releases/download/older-tag/app_9_amd64.deb"


def _assertion(data: bytes, revision: int, snap_id: str = "SNAPID", size: int | None = None) -> bytes:
    import base64
    d = base64.urlsafe_b64encode(hashlib.sha3_384(data).digest()).decode().rstrip("=")
    return (f"type: snap-revision\nauthority-id: canonical\nsnap-sha3-384: {d}\ndeveloper-id: dev\nsnap-id: {snap_id}\n"
            f"snap-revision: {revision}\nsnap-size: {size if size is not None else len(data)}\nsign-key-sha3-384: k\n\nSIGNATURE\n").encode()


def test_the_store_assertion_must_name_the_same_snap_revision_and_size(tmp_path):
    data = b"snap-bytes"
    a = {"name": "x.snap", "revision": 11, "url": "https://api.snapcraft.io/api/v1/snaps/download/SNAPID_11.snap", "assertion_asset": "rev11.assertion"}
    asked = []

    def dl(url, *args, accept=None, **k):
        asked.append((url, accept))
        return _assertion(data, 11)
    p = B.store_assertion(a, data, tmp_path, dl)
    assert p.read_bytes() == _assertion(data, 11) and asked[0][1] == "application/x.ubuntu.assertion"
    assert asked[0][0].startswith("https://api.snapcraft.io/v2/assertions/snap-revision/")
    for bad in (_assertion(data, 12), _assertion(data, 11, snap_id="OTHER"), _assertion(data, 11, size=1), _assertion(b"other", 11)):
        with pytest.raises(B.Refused, match="assertion does not match"):
            B.store_assertion(a, data, tmp_path, lambda url, *x, bad=bad, **k: bad)


def _pyinstaller(members: list[tuple[str, str, bytes]], compress=True) -> bytes:
    import struct
    import zlib
    head = b"\x7fELF-bootloader"
    body, toc = b"", b""
    for name, tc, blob in members:
        stored = zlib.compress(blob) if compress else blob
        nm = name.encode() + b"\0"
        nm += b"\0" * (-(18 + len(nm)) % 16)
        toc += struct.pack("!IIIIBc", 18 + len(nm), len(body), len(stored), len(blob), 1 if compress else 0, tc.encode()) + nm
        body += stored
    cookie = struct.Struct("!8sIIii64s")
    pkg_len = len(body) + len(toc) + cookie.size
    return head + body + toc + cookie.pack(B.PYI_MAGIC, pkg_len, len(body), len(toc), 312, b"libpython3.12.so.1.0")


def test_pyinstaller_members_are_read_from_the_archive_at_the_end_of_the_executable():
    data = _pyinstaller([("libstdc++.so.6", "b", b"LIB"), ("pkg/mod.txt", "x", b"TEXT")])
    assert B.pyinstaller_members(data) == [("libstdc++.so.6", "b", b"LIB"), ("pkg/mod.txt", "x", b"TEXT")]
    assert B.pyinstaller_members(_pyinstaller([("a", "b", b"A")], compress=False)) == [("a", "b", b"A")]
    with pytest.raises(B.Refused, match="not a PyInstaller"):
        B.pyinstaller_members(b"\x7fELF plain")


def test_the_build_machines_libraries_inside_the_sidecar_join_the_inventory_by_bytes(tmp_path):
    lib = _elf(b"\x41" * 20, soname="libstdc++.so.6")
    gcc = _deb(tmp_path / "libstdc++6.deb", "libstdc++6", "14.2.0-4ubuntu2~24.04.1",
               {"usr/lib/x86_64-linux-gnu/libstdc++.so.6.0.33": lib, "usr/lib/x86_64-linux-gnu/libstdc++.so.6": ("link", "libstdc++.so.6.0.33")},
               source="gcc-14 (14.2.0-4ubuntu2~24.04.1)")
    root = tmp_path / "root"
    (root / "usr/bin").mkdir(parents=True)
    (root / "usr/bin/redevops-sidecar").write_bytes(_pyinstaller([
        ("libstdc++.so.6", "b", lib), ("libpython3.12.so.1.0", "b", _elf(b"\x42" * 20)),
        ("_duckdb.cpython-312-x86_64-linux-gnu.so", "b", _elf(b"\x43" * 20)), ("yaml/_yaml.cpython-312-x86_64-linux-gnu.so", "b", b"E"),
        ("Licenses/about.json", "x", b"{}")]))
    seen = {}

    def resolve(entries, kind, arch, fp, tools, when, names, hints, cache):
        seen["paths"], seen["kind"] = sorted(e["path"] for e in entries), kind
        return A.ArchiveIndex.of(A.L.debs_index([gcc]))
    spec = {"path": "usr/bin/redevops-sidecar", "format": "pyinstaller", "not_from_ubuntu": {"libpython3.12.so.1.0": "CPython"}}
    emb = B.embedded_inventory(root, spec, "amd64", datetime(2026, 12, 23, tzinfo=timezone.utc), tmp_path / "c", None, resolve=resolve)
    assert seen == {"paths": ["libpython3.12.so.1.0", "libstdc++.so.6"], "kind": "appimage"}, "only the top-level libraries, never extension modules"
    assert emb["unresolved"] == []
    [pk] = emb["packages"]
    assert (pk["package"], pk["version"], pk["source"], pk["source_version"]) == ("libstdc++6", "14.2.0-4ubuntu2~24.04.1", "gcc-14", "14.2.0-4ubuntu2~24.04.1")
    assert pk["files"] == ["usr/bin/redevops-sidecar!libstdc++.so.6"] and pk["embedded_in"] == "usr/bin/redevops-sidecar"
    assert {f["path"]: f["origin"] for f in emb["files"]}["usr/bin/redevops-sidecar!libpython3.12.so.1.0"] == "application-component"
    # an unmatched library not named by the plan stays unresolved; a name the archive does not hold refuses (a stale plan)
    emb = B.embedded_inventory(root, dict(spec, not_from_ubuntu={}), "amd64", datetime(2026, 12, 23, tzinfo=timezone.utc), tmp_path / "c", None, resolve=resolve)
    assert emb["unresolved"] == ["usr/bin/redevops-sidecar!libpython3.12.so.1.0"]
    with pytest.raises(B.Refused, match="stale"):
        B.embedded_inventory(root, dict(spec, not_from_ubuntu={"libpython3.12.so.1.0": "x", "libz.so.1": "y"}), "amd64",
                             datetime(2026, 12, 23, tzinfo=timezone.utc), tmp_path / "c", None, resolve=resolve)


def test_the_notices_tar_holds_the_licenses_folder_and_every_copyright_file_and_is_reproducible(tmp_path):
    import os
    import tarfile
    root = tmp_path / "root"
    for p, b in {"usr/lib/App X/Licenses/THIRD_PARTY_NOTICES.txt": b"N", "usr/share/doc/libfoo1/copyright": b"C",
                 "usr/share/doc/libfoo1/changelog.Debian.gz": b"G", "usr/bin/app": b"\x7fELF"}.items():
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_bytes(b)
    (root / "usr/share/doc/libfoo-dev").mkdir(parents=True)
    os.symlink("../libfoo1/copyright", root / "usr/share/doc/libfoo-dev/copyright")
    names = B.notices_tar(root, tmp_path / "a.tar")
    assert sorted(names) == ["usr/lib/App X/Licenses/THIRD_PARTY_NOTICES.txt", "usr/share/doc/libfoo-dev/copyright", "usr/share/doc/libfoo1/copyright"]
    with tarfile.open(tmp_path / "a.tar") as t:
        m = {x.name: x for x in t.getmembers()}
        assert m["usr/share/doc/libfoo-dev/copyright"].issym() and all(x.mtime == 0 and x.uid == 0 for x in m.values())
    B.notices_tar(root, tmp_path / "b.tar")
    assert (tmp_path / "a.tar").read_bytes() == (tmp_path / "b.tar").read_bytes()
    assert not B.is_binary(tmp_path / "a.tar")


def _extras_plan(tmp_path):
    plan = _tiny_plan(tmp_path, {"deb": b"d", "snap": b"s"})
    plan.update({"app_sources_index": "app-idx.json", "map_asset": "map.json", "sums_asset": "SHA256SUMS", "label": "L",
                 "application_sources": [{"name": "app", "asset": "app-0123456789ab.tar", "url": "https://github.com/o/app",
                                          "commit": "0123456789ab" + "0" * 28, "sha256": hashlib.sha256(b"TAR").hexdigest()}],
                 "component_sources": [{"component": "c", "version": "1", "licence": "MPL-2.0", "asset": "c-1.crate",
                                        "url": "https://static.crates.io/crates/c/c-1.crate", "sha256": hashlib.sha256(b"CRATE").hexdigest()}]})
    return plan


def test_extra_sources_keep_only_the_pinned_bytes_from_the_allowed_registries(tmp_path):
    plan = _extras_plan(tmp_path)
    hosts = []

    def dl(url, allowed, **k):
        hosts.append(allowed)
        return b"CRATE"
    idx = B.extra_sources(plan, tmp_path / "x", dl, lambda url, commit, name: b"TAR")
    doc = json.loads(idx.read_text())
    assert [f["asset"] for f in doc["files"]] == ["app-0123456789ab.tar", "c-1.crate"] and hosts == [B.COMPONENT_HOSTS]
    with pytest.raises(B.Refused, match="pinned bytes"):
        B.extra_sources(plan, tmp_path / "y", dl, lambda *a: b"OTHER")
    with pytest.raises(B.Refused, match="registry"):
        B.extra_sources(plan, tmp_path / "z", lambda *a, **k: b"OTHER", lambda *a: b"TAR")
    assert B.extra_sources(_tiny_plan(tmp_path, {"deb": b"d", "snap": b"s"}), tmp_path / "w") is None
    with pytest.raises(B.Refused):
        B._download("https://example.org/c-1.crate", B.COMPONENT_HOSTS)
    with pytest.raises(B.Refused):
        B._download("http://static.crates.io/crates/c/c-1.crate", B.COMPONENT_HOSTS)


def _stage_inputs(tmp_path, plan):
    a = plan["artifacts"][0]
    inv_dir, src, ext = tmp_path / "inv", tmp_path / "src", tmp_path / "ext"
    for d in (inv_dir, src, ext):
        d.mkdir()
    inv = {"schema": B.L.SCHEMA, "artifact": {"name": a["name"], "sha256": a["sha256"], "kind": "snap", "arch": "amd64"}, "unresolved": [],
           "packages": [{"package": "libstdc++6", "version": "1", "source": "gcc-14", "source_version": "1", "architecture": "amd64",
                         "files": ["usr/bin/s!libstdc++.so.6"], "embedded_in": "usr/bin/s"}]}
    (inv_dir / "inv-9.json").write_text(json.dumps(inv))
    (src / "gcc-14_1.dsc").write_bytes(b"Format: 3.0\n")
    index = {"schema": B.U.SCHEMA, "artifacts": [], "packages": [{"source": "gcc-14", "version": "1", "origin": "ubuntu-archive", "binaries": [],
             "artifacts": [a["sha256"]], "files": [{"name": "gcc-14_1.dsc", "asset": "gcc-14_1.dsc", "sha256": hashlib.sha256(b"Format: 3.0\n").hexdigest(), "size": 12}]}]}
    (src / "idx.json").write_text(json.dumps(index))
    (ext / "app-0123456789ab.tar").write_bytes(b"TAR")
    (ext / "c-1.crate").write_bytes(b"CRATE")
    B.extra_sources(plan, ext, lambda *a, **k: b"CRATE", lambda *a: b"TAR")
    return inv_dir, src, ext


def test_stage_with_extras_writes_the_map_and_the_sums_and_refuses_a_binary(tmp_path):
    plan = _extras_plan(tmp_path)
    inv_dir, src, ext = _stage_inputs(tmp_path, plan)
    with pytest.raises(B.Refused, match="--extras"):
        B.stage(plan, inv_dir, src, tmp_path / "s0")
    names = B.stage(plan, inv_dir, src, tmp_path / "s1", ext)
    assert names == sorted(["inv-9.json", "idx.json", "gcc-14_1.dsc", "app-idx.json", "app-0123456789ab.tar", "c-1.crate", "map.json", "SHA256SUMS"])
    m = json.loads((tmp_path / "s1/map.json").read_text())
    [row] = m["artifacts"]
    assert row["sha256"] == plan["artifacts"][0]["sha256"] and row["source_packages"] == [
        {"source": "gcc-14", "version": "1", "origin": "ubuntu-archive", "assets": ["gcc-14_1.dsc"], "embedded": ["usr/bin/s"]}]
    assert [f["asset"] for f in m["application_sources"]["files"]] == ["app-0123456789ab.tar", "c-1.crate"]
    sums = dict(reversed(l.split("  ")) for l in (tmp_path / "s1/SHA256SUMS").read_text().splitlines())
    assert set(sums) == set(names) - {"SHA256SUMS"} and sums["c-1.crate"] == hashlib.sha256(b"CRATE").hexdigest()
    (ext / "c-1.crate").write_bytes(b"\x7fELF")
    with pytest.raises(B.Refused, match="pinned bytes"):
        B.stage(plan, inv_dir, src, tmp_path / "s2", ext)
    (ext / "c-1.crate").write_bytes(b"CRATE")
    (src / "gcc-14_1.dsc").write_bytes(b"\x7fELF-not-a-dsc")
    index = json.loads((src / "idx.json").read_text())
    index["packages"][0]["files"][0].update(sha256=hashlib.sha256(b"\x7fELF-not-a-dsc").hexdigest(), size=14)
    (src / "idx.json").write_text(json.dumps(index))
    with pytest.raises(B.Refused, match="binary"):
        B.stage(plan, inv_dir, src, tmp_path / "s3", ext)


def test_the_workflow_makes_the_extra_sources_before_staging_and_passes_them_on():
    steps = _wf()["jobs"]["sources"]["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    x = next(i for i, r in enumerate(runs) if "extra-sources" in r)
    st = next(i for i, r in enumerate(runs) if " stage " in r)
    assert x < st and "--extras extras" in runs[st]
    inv = _wf()["jobs"]["inventory"]["steps"]
    assert next(s for s in inv if str(s.get("uses", "")).startswith("actions/upload-artifact@"))["with"]["path"] == "inventories/*"


def _snap_root(root: Path, arch="amd64", version="0.1.12", commit="0123456789ab" + "0" * 28, comps=()):
    (root / "meta").mkdir(parents=True, exist_ok=True)
    (root / "meta/snap.yaml").write_text(f"name: railsapps\ntitle: X\nversion: {version}\nsummary: s\narchitectures:\n- {arch}\nbase: core24\n")
    lic = root / "usr/lib/App X/Licenses"
    lic.mkdir(parents=True, exist_ok=True)
    about = {"build": {"platform": B.PLATFORM[arch], "source": {"commit": commit, "dirty_files": 0}, "ui_bundle": {"pin": {"source_commit": commit}}},
             "notices": {"components": [{"name": n, "version": v, "declared": d} for n, v, d in comps]}}
    (lic / "about.json").write_text(json.dumps(about))
    return root


def test_a_snap_must_name_the_plans_snap_version_and_architecture(tmp_path):
    plan = {"version": "0.1.12"}
    a = {"name": "railsapps_0.1.12_amd64.snap", "arch": "amd64"}
    assert B.identity_problems(plan, a, _snap_root(tmp_path / "ok")) == []
    assert "architectures" in B.identity_problems(plan, a, _snap_root(tmp_path / "arm", arch="arm64"))[0]
    assert "version" in B.identity_problems(plan, a, _snap_root(tmp_path / "v", version="0.1.11"))[0]
    (tmp_path / "flow/meta").mkdir(parents=True)
    (tmp_path / "flow/meta/snap.yaml").write_text("name: railsapps\nversion: '0.1.12'\narchitectures: [amd64]\n")
    assert B.identity_problems(plan, a, tmp_path / "flow") == []


def test_every_source_obligation_component_of_the_bundle_must_be_covered_by_the_plan(tmp_path):
    plan = _extras_plan(tmp_path)
    plan["application_sources"][0]["covers"] = [["app", "1.0"]]
    plan["component_sources"][0]["covers"] = [["c", "1"]]
    a = {"about": "usr/lib/App X/Licenses/about.json", "arch": "amd64"}
    comps = [("app", "1.0", "AGPL-3.0-or-later"), ("c", "1", "MPL-2.0"), ("m", "2", "MIT")]
    assert B.coverage_problems(plan, a, _snap_root(tmp_path / "ok", comps=comps)) == []
    probs = B.coverage_problems(plan, a, _snap_root(tmp_path / "gap", comps=comps + [("lgpl", "3", "LGPL-2.1-or-later")]))
    assert probs == ["lgpl 3 (LGPL-2.1-or-later): no exact source in the plan"]
    probs = B.coverage_problems(plan, a, _snap_root(tmp_path / "bump", comps=[("app", "1.0", "AGPL"), ("c", "2", "MPL-2.0")]))
    assert any("c 2" in p for p in probs) and any("does not list" in p for p in probs), "another version is never accepted"
    probs = B.coverage_problems(plan, a, _snap_root(tmp_path / "commit", commit="f" * 40, comps=comps))
    assert any("build.source.commit" in p for p in probs)
    assert any("build.platform" in p for p in B.coverage_problems(plan, a, _snap_root(tmp_path / "arm", arch="arm64", comps=comps)))


def test_inventory_reads_one_unsquashed_snap_for_its_checks_embedded_libraries_notices_and_assertion(tmp_path, monkeypatch):
    plan = _extras_plan(tmp_path)
    plan["version"] = "0.1.12"
    plan["application_sources"][0]["covers"], plan["component_sources"][0]["covers"] = [], []
    a = plan["artifacts"][0]
    a.update(name="railsapps_0.1.12_amd64.snap", notices_asset="notices.tar", assertion_asset="rev.assertion", about="usr/lib/App X/Licenses/about.json",
             embedded=[{"path": "usr/bin/s", "format": "pyinstaller"}])
    pub = tmp_path / "pub"
    pub.mkdir()
    (pub / a["name"]).write_bytes(b"s")
    (pub / "rev.assertion").write_text("type: snap-revision\n")
    roots = []
    monkeypatch.setattr(B.L, "unsquash", lambda path, off, dest: roots.append(dest) or _snap_root(dest))

    def scan(art, kind, arch, deb, when, cache, by_path, root, names):
        assert root == roots[0]
        return {"schema": B.L.SCHEMA, "artifact": {"name": art.name, "sha256": a["sha256"]}, "unresolved": [],
                "packages": [{"package": "libfoo1", "version": "1", "source": "foo", "source_version": "1", "architecture": "amd64", "files": []}]}

    def embedded(root, spec, arch, when, cache, names):
        return {"in": spec["path"], "libraries": ["libstdc++.so.6", "libz.so.1"], "files": [],
                "packages": [{"package": "libstdc++6", "version": "2", "source": "gcc-14", "source_version": "2", "architecture": "amd64",
                              "files": ["usr/bin/s!libstdc++.so.6"], "embedded_in": "usr/bin/s"}], "unresolved": ["usr/bin/s!libz.so.1"]}
    out = tmp_path / "inv"
    written = B.inventory(plan, "amd64", pub, out, None, tmp_path / "c", scan=scan, embedded=embedded)
    inv = json.loads(written[0].read_text())
    assert [s["source"] for s in inv["sources"]] == ["foo", "gcc-14"] and inv["unresolved"] == ["usr/bin/s!libz.so.1"]
    assert inv["embedded"][0]["in"] == "usr/bin/s" and len(roots) == 1 and "archive_notices" not in inv
    assert (out / "notices.tar").is_file() and (out / "rev.assertion").read_text() == "type: snap-revision\n"
    a["arch"] = "arm64"
    plan["debs"]["arm64"] = plan["debs"]["amd64"]
    with pytest.raises(B.Refused, match="architectures"):
        B.inventory(plan, "arm64", pub, tmp_path / "inv2", None, tmp_path / "c", scan=scan, embedded=embedded)


def test_real_ubuntu_source_file_headers_are_not_taken_for_binaries(tmp_path):
    import bz2
    import lzma
    heads = {"x_1.dsc": b"-----BEGIN PGP SIGNED MESSAGE-----\n", "x_1.orig.tar.xz": lzma.compress(b"t"), "x_1.orig.tar.gz": gzip.compress(b"t"),
             "x_1.orig.tar.bz2": bz2.compress(b"t"), "x_1.debian.tar.zst": b"\x28\xb5\x2f\xfd....", "x_1.diff.gz": gzip.compress(b"d"),
             "x_1.orig.tar.xz.asc": b"-----BEGIN PGP SIGNATURE-----\n", "app-0123.tar": b"pax_global_header\0"}
    for n, b in heads.items():
        (tmp_path / n).write_bytes(b)
        assert not B.is_binary(tmp_path / n), n
    for n, b in {"a.bin": b"\x7fELF", "b.tar": b"hsqs", "c.x": b"!<arch>\n", "d.snap": b"text"}.items():
        (tmp_path / n).write_bytes(b)
        assert B.is_binary(tmp_path / n), n


def test_the_cli_stage_refuses_a_plan_with_extras_when_the_extras_directory_is_missing(tmp_path, capsys):
    plan = _extras_plan(tmp_path)
    inv_dir, src, ext = _stage_inputs(tmp_path, plan)
    pf = tmp_path / "plan.json"
    pf.write_text(json.dumps(plan))
    assert B.main(["stage", "--plan", str(pf), "--inventories", str(inv_dir), "--sources", str(src), "--extras", str(tmp_path / "none"),
                   "--into", str(tmp_path / "out")]) == 2
    assert "--extras is required" in capsys.readouterr().err


def test_a_first_party_path_of_the_plan_takes_only_that_unresolved_file():
    inv = {"files": [{"path": "usr/bin/rails-mcp", "type": "file", "origin": "unresolved", "why": "x"},
                     {"path": "usr/lib/libz.so.1", "type": "file", "origin": "unresolved"}], "unresolved": ["usr/bin/rails-mcp", "usr/lib/libz.so.1"]}
    B.first_party_paths(inv, {"usr/bin/rails-mcp": "externalBin"})
    assert inv["unresolved"] == ["usr/lib/libz.so.1"] and inv["files"][0] == {"path": "usr/bin/rails-mcp", "type": "file", "origin": "first-party",
                                                                               "match": "plan path", "evidence": "externalBin"}
    with pytest.raises(B.Refused, match="stale"):
        B.first_party_paths(inv, {"usr/bin/rails-mcp": "again"})
    with pytest.raises(B.Refused, match="stale"):
        B.first_party_paths(inv, {"usr/bin/other": "x"})


# -- the second 0.1.11 backfill: the .debs as bundles, AppImages unpacked for their sidecar, the archive's notices ---------------------------

V2 = ROOT / "packaging/release/backfill/r0prime-v0.1.12-linux-sources-v2.json"


def test_the_second_0111_plan_adds_only_new_names_to_the_same_release_and_covers_every_published_linux_file():
    first, plan = B.load_plan(PLAN), B.load_plan(V2)
    assert plan["release_tag"] == first["release_tag"] == "r0prime-v0.1.12" and plan["version"] == "0.1.11"
    old_names = {a["inventory_asset"] for a in first["artifacts"]} | {first["index_asset"], "SHA256SUMS"}
    new_names = {a[k] for a in plan["artifacts"] for k in ("inventory_asset", "notices_asset", "assertion_asset") if a.get(k)}
    new_names |= {plan[k] for k in ("index_asset", "app_sources_index", "map_asset", "sums_asset")}
    assert not new_names & old_names, "a regenerated file under an old name would refuse the run (other bytes)"
    by_sha = {a["sha256"]: a for a in plan["artifacts"]}
    assert {a["sha256"] for a in first["artifacts"]} | {d["sha256"] for d in first["debs"].values()} == set(by_sha)
    for a in plan["artifacts"]:
        assert [e["path"] for e in a["embedded"]] == ["usr/bin/redevops-sidecar"] and a["about"] and a["notices_asset"]
    commits = {s["commit"] for s in plan["application_sources"] if s["name"] == "agentic-os"}
    assert commits == {"8cf9e4eb29f9427571108498d215b219bd32fb15", "9656b3775cc81e06308dddf2afaf0ee403e52d51"}


def test_a_deb_bundle_is_its_own_payload_with_its_control_checked(tmp_path):
    lib = _elf(b"\x51" * 20)
    d = _deb(tmp_path / "App_0.1.11_amd64.deb", "agentic-apps", "0.1.11", {"usr/bin/app": lib, "usr/lib/App X/Licenses/about.json": b"{}",
                                                                            "usr/bin/alias": ("link", "app")})
    root = tmp_path / "root"
    B.unpack(d, "deb", root)
    assert (root / "usr/bin/app").read_bytes() == lib
    inv = B.deb_inventory(d, "amd64", root, {"version": "0.1.11"})
    assert inv["artifact"]["kind"] == "deb" and inv["unresolved"] == [] and inv["sources"] == []
    assert {f["path"]: f["origin"] for f in inv["files"]} == {"usr/bin/app": "first-party", "usr/lib/App X/Licenses/about.json": "first-party", "usr/bin/alias": "link"}
    with pytest.raises(B.Refused, match="the plan 0.1.12"):
        B.deb_inventory(d, "amd64", root, {"version": "0.1.12"})
    with pytest.raises(B.Refused, match="for arm64"):
        B.deb_inventory(d, "arm64", root, {"version": "0.1.11"})


def test_the_archives_copyright_file_is_added_for_a_package_whose_notice_the_bundle_lacks(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    V = "14.2.0-4ubuntu2~24.04.1"
    # as in Ubuntu: libstdc++6's doc directory is a link to gcc-14-base, whose .deb holds the copyright file
    _deb(cache / f"libstdc++6_{V}_amd64.deb", "libstdc++6", V, {"usr/share/doc/libstdc++6": ("link", "gcc-14-base")}, source=f"gcc-14 ({V})")
    base = _deb(tmp_path / f"gcc-14-base_{V}_amd64.deb", "gcc-14-base", V, {"usr/share/doc/gcc-14-base/copyright": b"GCC RLE"}, source=f"gcc-14 ({V})")
    _deb(cache / "libfoo1_1:2.0-1_amd64.deb", "libfoo1", "1:2.0-1", {"usr/share/doc/libfoo1/copyright": b"FOO"})
    _deb(cache / "libfoo1_1:2.0-1_arm64.deb", "libfoo1", "1:2.0-1", {"usr/share/doc/libfoo1/copyright": b"WRONG ARCH"}, arch="arm64")
    pk = lambda n, v, **k: dict({"package": n, "version": v, "architecture": "amd64", "notice": None, "source_version": v}, **k)
    inv = {"artifact": {"arch": "amd64"}, "packages": [pk("libstdc++6", V, embedded_in="usr/bin/s"), pk("libfoo1", "1:2.0-1"), pk("libfoo1", "1:2.0-1", embedded_in="x"),
                                                        pk("libok1", "1", notice={"path": "usr/share/doc/libok1/copyright"})]}
    asked = []

    def pubs(name, arch, when):
        asked.append(name)
        return [{"version": V, "source_version": V, "self_link": "x"}]

    def dl(pub, c):
        target = c / base.name
        target.write_bytes(base.read_bytes())
        return target
    files, recs = B.archive_notices(inv, cache, None, datetime(2026, 12, 16, tzinfo=timezone.utc), pubs, dl)
    assert files == [(f"archive-copyright/libstdc++6_{V}_amd64/copyright", b"GCC RLE"), ("archive-copyright/libfoo1_1%3a2.0-1_amd64/copyright", b"FOO")]
    assert asked == ["gcc-14-base"] and recs[0]["copyright_of"] == "gcc-14-base" and len(recs) == 2, "the duplicate package entry is added once"
    with pytest.raises(B.Refused, match="not in the inventory's download cache"):
        B.archive_notices({"artifact": {"arch": "amd64"}, "packages": [pk("libbar1", "2")]}, cache)
    _deb(cache / "libnone1_1_amd64.deb", "libnone1", "1", {"usr/share/doc/libnone1/README": b"x"})
    with pytest.raises(B.Refused, match="no copyright file"):
        B.archive_notices({"artifact": {"arch": "amd64"}, "packages": [pk("libnone1", "1")]}, cache)
    root = tmp_path / "root"
    (root / "usr/share/doc/libok1").mkdir(parents=True)
    (root / "usr/share/doc/libok1/copyright").write_bytes(b"OK")
    names = B.notices_tar(root, tmp_path / "n.tar", files)
    assert names[0] == "usr/share/doc/libok1/copyright" and len(names) == 3
    with pytest.raises(B.Refused, match="archive-copyright"):
        B.notices_tar(root, tmp_path / "m.tar", [("usr/share/doc/libok1/copyright", b"X")])
    with pytest.raises(B.Refused, match="archive-copyright"):
        B.notices_tar(root, tmp_path / "d.tar", [files[0], files[0]])


def test_archive_notices_are_opt_in_so_the_published_plans_output_is_unchanged():
    assert not B.load_plan(EDGE).get("archive_notices") and not B.load_plan(PLAN).get("archive_notices")
    assert B.load_plan(V2)["archive_notices"] is True
