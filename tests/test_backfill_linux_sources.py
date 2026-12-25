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
