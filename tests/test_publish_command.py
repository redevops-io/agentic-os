"""The publication command (scripts/release/publish.py) against stand-ins for `gh` and `aws` that record every change they are asked to make.

Synthetic identities only. The stand-in "public URL" is a file:// URL of what was uploaded, so the public-download verification is real code.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PUBLISH = ROOT / "scripts" / "release" / "publish.py"
SELFTEST = ROOT / "scripts" / "release" / "privacy_selftest.py"
TERM = "zqsyntheticoperator"
CLEAN = b"ledger: <home>/ledger\n"

FAKE_GH = r'''#!__PYTHON__
import hashlib, json, os, pathlib, shutil, sys
state_file = pathlib.Path(os.environ["FAKE_STATE"]); state = json.loads(state_file.read_text()); a = sys.argv[1:]
store = state_file.parent / "store"; store.mkdir(exist_ok=True)
def opt(name, default=None): return a[a.index(name) + 1] if name in a else default
def save(): state_file.write_text(json.dumps(state))
def asset(path, tag):
    p = pathlib.Path(path); data = p.read_bytes()
    if os.environ.get("FAKE_CORRUPT"): data = data + b"x"
    (store / (tag + "-" + p.name)).write_bytes(data)
    state["next"] += 1
    return {"id": state["next"], "name": p.name, "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "updated_at": "2026-12-01T00:00:00Z", "browser_download_url": (store / (tag + "-" + p.name)).as_uri()}
rels = state["releases"]
if a[:2] == ["release", "view"]:
    if a[2] not in rels: sys.stderr.write("release not found\n"); sys.exit(1)
    print(json.dumps({"databaseId": rels[a[2]]["id"]}))
elif a[0] == "api":
    path = [x for x in a[1:] if not x.startswith("--")][0]
    if "releases?per_page" in path: print(json.dumps(list(rels.values())))
    elif "/releases/tags/" in path: print(json.dumps(rels[path.rsplit("/", 1)[1]]))
    else: print(json.dumps(next(r for r in rels.values() if r["id"] == int(path.rsplit("/", 1)[1]))))
else:
    state["changes"].append(a)
    tag = a[2]
    if os.environ.get("FAKE_TOUCH_SOURCE"): pathlib.Path(os.environ["FAKE_TOUCH_SOURCE"]).write_bytes(b"changed after the scan: zqsyntheticoperator\n")
    if a[:2] == ["release", "create"]:
        state["next"] += 1
        rels[tag] = {"id": state["next"], "tag_name": tag, "name": opt("--title"), "draft": "--draft" in a, "assets": [],
                     "body": pathlib.Path(opt("--notes-file")).read_text() if "--notes-file" in a else "",
                     "published_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z"}
    elif a[:2] == ["release", "upload"]:
        assert "--clobber" not in a
        rels[tag]["assets"] += [asset(x, tag) for x in a[3:a.index("--repo")]]
    elif a[:2] == ["release", "edit"]:
        if "--notes-file" in a: rels[tag]["body"] = pathlib.Path(opt("--notes-file")).read_text()
        if "--draft=false" in a: rels[tag]["draft"] = False
    save()
'''

FAKE_AWS = r'''#!__PYTHON__
import json, os, pathlib, shutil, sys
a = sys.argv[1:]; bucket = pathlib.Path(os.environ["FAKE_BUCKET"])
opt = lambda n: a[a.index(n) + 1]
key = bucket / opt("--key")
if a[1] == "head-object":
    if key.exists(): sys.exit(0)
    sys.stderr.write("An error occurred (404) when calling the HeadObject operation: Not Found\n"); sys.exit(254)
assert a[1] == "put-object" and opt("--if-none-match") == "*" and not key.exists()
with open(os.environ["FAKE_STATE"], "a") as f: f.write(opt("--key") + "\n")
key.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(opt("--body"), key)
'''


class World:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, body in (("gh", FAKE_GH), ("aws", FAKE_AWS)):
            (self.bin / name).write_text(body.replace("__PYTHON__", sys.executable))
            (self.bin / name).chmod(0o755)
        self.state = tmp / "state.json"
        self.state.write_text(json.dumps({"releases": {}, "changes": [], "next": 100}))
        self.n = 0

    def file(self, name: str, data: bytes = CLEAN) -> Path:
        self.n += 1
        d = self.tmp / f"src{self.n}"
        d.mkdir()
        (d / name).write_bytes(data)
        return d / name

    def run(self, *args: str, denylist: bool = True, **env) -> subprocess.CompletedProcess:
        base = {"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_STATE": str(self.state), **env}
        if denylist:
            base["PRIVACY_DENYLIST"] = TERM
        return subprocess.run([sys.executable, "-I", str(PUBLISH), *args], capture_output=True, text=True, env=base, timeout=300)

    @property
    def doc(self) -> dict:
        return json.loads(self.state.read_text())

    def changes(self) -> list[list[str]]:
        return self.doc["changes"]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def create(w: World, *files: str, tag="v9.9.9", extra=(), **kw):
    return w.run("github", "--repo", "o/r", "--tag", tag, "--create", "--target", "main", "--title", "Release", *extra,
                 "--receipt", str(w.tmp / f"receipt-{w.n}.json"), *files, **kw)


def test_a_new_release_is_made_public_only_after_its_bytes_are_proven(world):
    f, notes = world.file("SHA256SUMS", b"0" * 64 + b"  a.dmg\n"), world.file("notes.md", b"Notes.\n")
    q = create(world, str(f), f"EVIDENCE-macos.txt={world.file('EVIDENCE.txt')}", extra=("--notes-file", str(notes)))
    assert q.returncode == 0, q.stdout + q.stderr
    verbs = [(c[1], "--draft" in c, "--draft=false" in c) for c in world.changes()]
    assert verbs == [("create", True, False), ("upload", False, False), ("edit", False, True)]
    assert all("--clobber" not in c for c in world.changes())
    rel = world.doc["releases"]["v9.9.9"]
    assert not rel["draft"] and sorted(a["name"] for a in rel["assets"]) == ["EVIDENCE-macos.txt", "SHA256SUMS"]
    receipt = json.loads(next(world.tmp.glob("receipt-*.json")).read_text())
    assert receipt["public"] and "public downloads" in receipt["verified"] and receipt["denylist_terms"] == 1 and TERM not in json.dumps(receipt)


@pytest.mark.parametrize("name,data", [("EVIDENCE.txt", b"ledger: /Users/jdoe/x\n"), ("EVIDENCE.txt", f"by {TERM}\n".encode()), ("blob.bin", b"\x00\x01")])
def test_a_finding_sends_nothing_at_all(world, name, data):
    q = create(world, str(world.file("SHA256SUMS")), str(world.file(name, data)))
    assert q.returncode == 1 and "nothing was sent" in q.stderr and world.changes() == []
    assert TERM not in q.stdout + q.stderr and "jdoe" not in q.stdout + q.stderr


def test_findings_in_the_notes_or_the_title_also_send_nothing(world):
    notes = world.file("n.md", b"built on /home/jdoe/x\n")
    assert create(world, str(world.file("a.txt")), extra=("--notes-file", str(notes))).returncode == 1
    q = world.run("github", "--repo", "o/r", "--tag", "v1.0.0", "--create", "--target", "main", "--title", f"by {TERM}",
                  "--receipt", str(world.tmp / "r.json"), str(world.file("a.txt")))
    assert q.returncode == 1 and world.changes() == [] and TERM not in q.stdout + q.stderr


def test_the_command_refuses_without_a_private_denylist(world):
    q = create(world, str(world.file("a.txt")), denylist=False)
    assert q.returncode == 1 and "denylist" in q.stderr and world.changes() == []


def test_what_is_uploaded_is_the_scanned_snapshot_not_the_file_as_it_is_later(world):
    f = world.file("EVIDENCE.txt")
    q = create(world, str(f), FAKE_TOUCH_SOURCE=str(f))                        # the source gains a finding after the scan
    assert q.returncode == 0, q.stdout + q.stderr
    assert (world.tmp / "store" / "v9.9.9-EVIDENCE.txt").read_bytes() == CLEAN and f.read_bytes() != CLEAN


def test_bytes_that_differ_from_the_scan_are_a_loud_failure_and_stay_a_draft(world):
    q = create(world, str(world.file("a.txt")), FAKE_CORRUPT="1")
    assert q.returncode == 1 and "PUBLISHED BYTES DIFFER" in q.stderr
    assert world.doc["releases"]["v9.9.9"]["draft"] and not any("--draft=false" in c for c in world.changes())
    assert not list(world.tmp.glob("receipt-*.json"))


def test_nothing_is_overwritten(world):
    assert create(world, str(world.file("a.txt"))).returncode == 0
    n = len(world.changes())
    assert create(world, str(world.file("b.txt"))).returncode == 1              # the release exists
    q = world.run("github", "--repo", "o/r", "--tag", "v9.9.9", "--receipt", str(world.tmp / "r2.json"), str(world.file("a.txt", b"other\n")))
    assert q.returncode == 1 and "nothing is overwritten" in q.stderr and len(world.changes()) == n
    q = world.run("github", "--repo", "o/r", "--tag", "v9.9.9", "--receipt", str(world.tmp / "r3.json"), str(world.file("c.txt")))
    assert q.returncode == 0, q.stdout + q.stderr
    assert sorted(a["name"] for a in world.doc["releases"]["v9.9.9"]["assets"]) == ["a.txt", "c.txt"]


def test_a_link_or_a_missing_file_is_not_published(world):
    real = world.file("a.txt")
    link = world.tmp / "link.txt"
    link.symlink_to(real)
    for bad in (str(link), str(world.tmp / "missing.txt")):
        assert create(world, bad).returncode == 1
    assert world.changes() == []


def r2(w: World, bucket: Path, *files: str, **kw):
    w.n += 1
    return w.run("r2", "--bucket", "b", "--prefix", "1.0.0/", "--endpoint-url", "https://x.invalid", "--public-url", bucket.as_uri(),
                 "--receipt", str(w.tmp / f"r2-{w.n}.json"), *files, FAKE_BUCKET=str(bucket), **kw)


def test_object_storage_is_scanned_written_once_and_verified(world):
    bucket, log = world.tmp / "bucket", world.tmp / "puts.log"
    bucket.mkdir()
    world.state = log
    q = r2(world, bucket, str(world.file("SHA256SUMS")), str(world.file("EVIDENCE.txt", b"/Users/jdoe/x\n")))
    assert q.returncode == 1 and not log.exists()
    q = r2(world, bucket, str(world.file("SHA256SUMS")))
    assert q.returncode == 0, q.stdout + q.stderr
    assert log.read_text().split() == ["1.0.0/SHA256SUMS"]
    q = r2(world, bucket, str(world.file("new.txt")), str(world.file("SHA256SUMS")))
    assert q.returncode == 1 and log.read_text().split() == ["1.0.0/SHA256SUMS"]                   # one clash: nothing of the set is written


def test_watch_fails_loudly_on_what_somebody_uploaded_directly(world):
    assert create(world, str(world.file("a.txt"))).returncode == 0
    assert create(world, str(world.file("b.txt")), tag="v9.9.8").returncode == 0
    q = world.run("watch", "--repo", "o/r", "--require-denylist")
    assert q.returncode == 0, q.stdout + q.stderr
    assert q.stdout.count("-> PASS") == 2
    doc = world.doc
    leak = world.tmp / "store" / "direct.txt"
    leak.write_bytes(f"{TERM}\n".encode())                                      # only the private term: no shape rule can find it
    assert list(doc["releases"]) == ["v9.9.9", "v9.9.8"]                          # it goes into the SECOND release scanned
    doc["releases"]["v9.9.8"]["assets"].append({"id": 999, "name": "direct.txt", "size": leak.stat().st_size, "digest": None,
                                                "updated_at": "2026-12-01T00:00:00Z", "browser_download_url": leak.as_uri()})
    world.state.write_text(json.dumps(doc))
    report = world.tmp / "watch.json"
    q = world.run("watch", "--repo", "o/r", "--require-denylist", "--json", str(report))
    assert q.returncode == 1 and "::error::PUBLISHED DATA REFUSED" in q.stdout
    # the list applies to every release; with it loaded the file is printed by its label (no digest: its public id), never its name
    assert "FINDING identity.denylist  asset-id:999!<denylist location" in q.stdout and "in 1 release(s): v9.9.8" in q.stdout
    assert "direct.txt" not in q.stdout
    assert TERM not in q.stdout + q.stderr + report.read_text()
    assert world.run("watch", "--repo", "o/r", "--require-denylist", denylist=False).returncode == 1
    world.state.write_text(json.dumps({"releases": {}, "changes": [], "next": 1}))
    assert world.run("watch", "--repo", "o/r").returncode == 1                       # nothing to scan is not a pass


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="needs bash")
def test_the_synthetic_self_test_passes_and_the_demonstration_fails_the_step(tmp_path):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    q = subprocess.run([sys.executable, "-I", str(SELFTEST), "run", "--seed", "pytest-1"], capture_output=True, text=True, env=env, timeout=600)
    assert q.returncode == 0 and " 0 failed" in q.stdout, q.stdout[-3000:]
    q = subprocess.run([sys.executable, "-I", str(SELFTEST), "demo-hit", "--seed", "pytest-2"], capture_output=True, text=True, env=env, timeout=600)
    assert q.returncode == 1 and "REFUSED" in q.stdout
    log = tmp_path / "job.log"
    log.write_text(q.stdout + q.stderr)
    c = subprocess.run([sys.executable, "-I", str(SELFTEST), "check-log", "--seed", "pytest-2", str(log)], capture_output=True, text=True, env=env, timeout=60)
    assert c.returncode == 0 and " 0 present" in c.stdout, c.stdout
