"""The privacy watch over live releases (scripts/release/publish.py watch) sets an asset aside as upstream's own source bytes only when that is proved
the way publication proves it: a source index on the same release lists the asset, GitHub's digest of the asset is the indexed sha256, and that sha256
is the upstream record's (packaging/sbom/ubuntu_sources.py verified_assets: Launchpad, the AppImage runtime pins, crates.io, PyPI, npm). Everything
else is scanned: our own files, unindexed files, and a listed file that is not proved (that one is also a finding). Offline: every upstream answer is
faked and every asset is a local file."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TAG = "r0prime-v9.9.9"
PRIVATE = b"connect to 10.1.2.3 for the build\n"           # what the scanner reports (net.private-ip) wherever it reads it


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


G = _load("source_gate", ROOT / "scripts" / "release" / "source_gate.py")
SRC = G.SRC
publish = _load("publish_for_watch_sources", ROOT / "scripts" / "release" / "publish.py")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def targz(member: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def tar(member: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class World:
    """A public release on disk, and the upstream records (Launchpad, crates.io's index) the watch asks."""

    def __init__(self, tmp: Path):
        self.dir = tmp / "assets"
        self.dir.mkdir()
        self.assets: list[dict] = []
        self.launchpad: dict[tuple[str, str], dict[str, str]] = {}     # (source, version) -> {file name: sha256 the archive publishes}
        self.crates: dict[str, list[dict]] = {}
        self.asked: list[str] = []

    def asset(self, name: str, data: bytes, digest: str | None = None) -> bytes:
        p = self.dir / name
        p.write_bytes(data)
        self.assets.append({"name": name, "size": len(data), "digest": "sha256:" + (digest or sha(data)), "browser_download_url": p.as_uri(),
                            "updated_at": "2026-12-26T00:00:00Z"})
        return data

    def release(self) -> dict:
        return {"tag_name": TAG, "id": 1, "name": TAG, "body": "sources", "draft": False, "updated_at": "2026-12-26T00:00:00Z", "assets": self.assets}

    def get_json(self, url: str):
        self.asked.append(url)
        if url.startswith(SRC.LP_API):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
            key = (q["source_name"], q["version"])
            if key not in self.launchpad:
                return {"entries": []}
            return {"entries": [{"source_package_name": key[0], "source_package_version": key[1], "self_link": f"https://api.launchpad.net/pub/{key[0]}/{key[1]}"}]}
        if url.startswith("https://api.launchpad.net/pub/"):
            source, version = url.split("?")[0].rsplit("/", 2)[-2:]
            return [{"url": f"https://launchpad.net/{source}/{version}/+files/{n}", "sha256": h, "size": 1} for n, h in self.launchpad[(source, version)].items()]
        raise AssertionError(f"unexpected upstream request {url}")

    def get(self, url: str) -> bytes:
        self.asked.append(url)
        name = url.rsplit("/", 1)[-1]
        return "".join(json.dumps(x) + "\n" for x in self.crates.get(name, [])).encode()


def ubuntu_pkg(source: str, version: str, files: dict[str, bytes]) -> dict:
    return {"source": source, "version": version, "origin": "ubuntu-archive", "artifacts": ["a" * 64],
            "files": [{"asset": n, "name": n, "sha256": sha(b), "size": len(b)} for n, b in files.items()]}


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path)
    monkeypatch.setitem(sys.modules, "source_gate", G)               # the gate (and its ubuntu_sources) these fakes patch is the one the watch uses
    monkeypatch.setattr(publish, "_releases", lambda repo, tag: [w.release()])
    monkeypatch.setattr(publish, "_upstream_record", lambda: (w.get_json, None))
    monkeypatch.setattr(SRC, "_get", w.get)
    monkeypatch.delenv("PRIVACY_DENYLIST", raising=False)
    monkeypatch.delenv("PRIVACY_DENYLIST_FILE", raising=False)
    return w


def run_watch(tmp_path, capsys) -> tuple[int, dict, str]:
    out = tmp_path / "watch.json"
    a = argparse.Namespace(repo="o/r", tag=TAG, full_within_hours=48.0, require_denylist=False, json=out)
    (tmp_path / "work").mkdir()
    code = publish.watch(a, tmp_path / "work")
    rep = json.loads(out.read_text())["releases"][0]
    return code, rep, capsys.readouterr().out


def rules_at(rep: dict) -> dict[str, set]:
    out: dict[str, set] = {}
    for f in rep["findings"]:
        out.setdefault(f["location"].split("!")[0].split(":")[0], set()).add(f["rule"])
    return out


def build(world: World) -> dict:
    """The release: verified upstream files, a listed file the archive does not publish with that sha256, a tampered listed file, an unindexed
    upstream-looking file, a crate, and our own files (the indexes, a git archive of our commit, a notices tar, a manifest)."""
    foo = {"foo_1.0.orig.tar.gz": targz("foo-1.0/AUTHORS", PRIVATE), "foo_1.0.dsc": b"Format: 3.0 (quilt)\n" + PRIVATE}
    bar = {"bar_2.0.orig.tar.gz": targz("bar-2.0/README", PRIVATE)}
    baz = {"baz_3.0.orig.tar.gz": targz("baz-3.0/README", PRIVATE)}
    for n, b in {**foo, **bar}.items():
        world.asset(n, b)
    world.asset("baz_3.0.orig.tar.gz", targz("baz-3.0/README", PRIVATE + b"tampered\n"))         # GitHub's digest is of these bytes
    world.asset("qux_1.0.orig.tar.gz", targz("qux-1.0/README", PRIVATE))                         # in no index
    crate = world.asset("selectors-0.36.1.crate", targz("selectors-0.36.1/Cargo.toml", PRIVATE))
    world.launchpad[("foo", "1.0")] = {n: sha(b) for n, b in foo.items()}
    world.launchpad[("bar", "2.0")] = {"bar_2.0.orig.tar.gz": "e" * 64, "bar_2.0.dsc": "d" * 64}                        # the archive's file is other bytes
    world.launchpad[("baz", "3.0")] = {n: sha(b) for n, b in baz.items()} | {"baz_3.0.dsc": "d" * 64}
    world.launchpad[("foo", "1.0")]["foo_1.0.debian.tar.xz"] = "c" * 64                         # not mirrored: only listed files count
    world.crates["selectors"] = [{"name": "selectors", "vers": "0.36.1", "cksum": sha(crate)}]
    linux = {"schema": SRC.SCHEMA, "artifacts": [], "packages": [ubuntu_pkg("foo", "1.0", foo), ubuntu_pkg("bar", "2.0", bar), ubuntu_pkg("baz", "3.0", baz)]}
    own_tar = world.asset("agentic-os-0123456789ab.tar", tar("agentic-os-0123456789ab/notes.txt", PRIVATE))
    app = {"schema": SRC.APP_SCHEMA, "release_tag": TAG, "version": "9.9.9", "files": [
        {"asset": "agentic-os-0123456789ab.tar", "kind": "git-archive", "name": "agentic-os", "commit": "0" * 40, "sha256": sha(own_tar),
         "size": len(own_tar), "url": "https://github.com/redevops-io/agentic-os"},
        {"asset": "selectors-0.36.1.crate", "kind": "registry-file", "name": "selectors", "version": "0.36.1", "sha256": sha(crate),
         "size": len(crate), "url": "https://static.crates.io/crates/selectors/selectors-0.36.1.crate"}]}
    # index names that do not end in -sources-index.json: an index is recognised by its schema
    world.asset("linux-sources-index-9.9.9.json", json.dumps(linux).encode())
    world.asset("application-sources-index-9.9.9.json", json.dumps(app).encode())
    world.asset("notices-9.9.9-snap-amd64.tar", tar("Licenses/NOTICE", PRIVATE))
    world.asset("release-manifest.json", json.dumps({"note": PRIVATE.decode()}).encode())
    return linux


def test_only_proved_upstream_files_are_set_aside_and_everything_else_is_scanned(world, tmp_path, capsys):
    build(world)
    code, rep, out = run_watch(tmp_path, capsys)
    found = rules_at(rep)
    aside = {"foo_1.0.orig.tar.gz", "foo_1.0.dsc", "selectors-0.36.1.crate"}
    assert rep["verbatim_sources_skipped"] == 3 and rep["source_index_files_listed"] == 5
    assert f"== {TAG}: all assets; 3 of 5 files its source indexes list set aside as verified upstream source (not scanned)" in out
    assert rep["source_indexes"] == ["application-sources-index-9.9.9.json", "linux-sources-index-9.9.9.json"]
    assert not aside & set(found), "a verified upstream file is not read"
    # listed but not proved: the archive publishes other bytes (bar), or GitHub's digest is not the indexed sha256 (baz): a finding AND scanned
    for n in ("bar_2.0.orig.tar.gz", "baz_3.0.orig.tar.gz"):
        assert found[n] == {"source.not-verified-upstream", "net.private-ip"}, n
    # in no index: scanned like any asset, no claim, so no source finding
    assert found["qux_1.0.orig.tar.gz"] == {"net.private-ip"}
    # our own files, among them the indexes themselves and the git archive the application index lists, are fully scanned
    for n in ("agentic-os-0123456789ab.tar", "notices-9.9.9-snap-amd64.tar", "release-manifest.json"):
        assert found[n] == {"net.private-ip"}, n
    assert rep["files"] == 1 + len(world.assets) - 3, "the notes page and every asset but the three set aside were scanned"
    assert code == 1 and "source index not verified" in out and "bar 2.0: bar_2.0.orig.tar.gz is not the archive's file" in out


def test_a_clean_release_whose_upstream_files_are_proved_passes(world, tmp_path, capsys):
    foo = {"foo_1.0.orig.tar.gz": targz("foo-1.0/AUTHORS", PRIVATE), "foo_1.0.dsc": b"Format: 3.0 (quilt)\n" + PRIVATE}
    for n, b in foo.items():
        world.asset(n, b)
    world.launchpad[("foo", "1.0")] = {n: sha(b) for n, b in foo.items()}
    world.asset("linux-sources-index-1.json", json.dumps({"schema": SRC.SCHEMA, "packages": [ubuntu_pkg("foo", "1.0", foo)]}).encode())
    code, rep, out = run_watch(tmp_path, capsys)
    assert code == 0 and rep["findings"] == [] and rep["verbatim_sources_skipped"] == 2 and rep["files"] == 2     # the notes and the index


def test_without_the_upstream_record_nothing_is_set_aside(world, tmp_path, monkeypatch, capsys):
    build(world)

    def down(url):
        raise SRC.Refused("download failed: launchpad (URLError)")
    monkeypatch.setattr(publish, "_upstream_record", lambda: (down, None))
    monkeypatch.setattr(SRC, "_get", down)
    code, rep, out = run_watch(tmp_path, capsys)
    found = rules_at(rep)
    assert code == 1 and rep["verbatim_sources_skipped"] == 0
    for n in ("foo_1.0.orig.tar.gz", "foo_1.0.dsc", "selectors-0.36.1.crate", "bar_2.0.orig.tar.gz", "baz_3.0.orig.tar.gz"):
        assert "source.not-verified-upstream" in found[n] and "net.private-ip" in found[n], n


def test_an_index_cannot_set_aside_our_own_file_or_itself(world, tmp_path, capsys):
    """A source index (anyone with write access can upload one) naming our manifest, or itself, as an Ubuntu source file proves nothing: the
    upstream record has no such file, so it is scanned and reported."""
    manifest = world.asset("release-manifest.json", json.dumps({"note": PRIVATE.decode()}).encode())
    world.launchpad[("foo", "1.0")] = {"foo_1.0.dsc": "d" * 64}
    pkg = {"source": "foo", "version": "1.0", "origin": "ubuntu-archive",
           "files": [{"asset": "release-manifest.json", "name": "release-manifest.json", "sha256": sha(manifest), "size": len(manifest)}]}
    world.asset("linux-sources-index-1.json", json.dumps({"schema": SRC.SCHEMA, "packages": [pkg]}).encode())
    code, rep, out = run_watch(tmp_path, capsys)
    found = rules_at(rep)
    assert code == 1 and rep["verbatim_sources_skipped"] == 0
    assert found["release-manifest.json"] == {"source.not-verified-upstream", "net.private-ip"}
    # an index that lists itself with a sha256 the archive publishes is still not set aside: an index is ours and always scanned
    world.assets.clear()
    body = {"schema": SRC.SCHEMA, "packages": []}
    world.asset("linux-sources-index-2.json", json.dumps(body).encode())
    idx_bytes = (world.dir / "linux-sources-index-2.json").read_bytes()
    world.launchpad[("foo", "1.0")] = {"linux-sources-index-2.json": sha(idx_bytes), "foo_1.0.dsc": "d" * 64}
    up, listed, indexes, probs = publish.verified_upstream_sources(
        {"assets": world.assets}, _fresh(tmp_path), world.get_json)
    assert indexes == {"linux-sources-index-2.json"} and "linux-sources-index-2.json" not in up


def _fresh(tmp_path: Path) -> Path:
    d = tmp_path / f"d{len(list(tmp_path.iterdir()))}"
    d.mkdir()
    return d


def test_application_index_registry_files_reuse_the_registry_check_and_git_archives_are_never_upstream():
    app = {"schema": SRC.APP_SCHEMA, "files": [
        {"asset": "agentic-os-abc.tar", "kind": "git-archive", "name": "agentic-os", "sha256": "1" * 64, "url": "https://github.com/x/y"},
        {"asset": "selectors-0.36.1.crate", "kind": "registry-file", "name": "selectors", "version": "0.36.1", "sha256": "2" * 64,
         "url": "https://static.crates.io/crates/selectors/selectors-0.36.1.crate"},
        {"asset": "pyinstaller-6.22.3.tar.gz", "kind": "registry-file", "name": "PyInstaller (bootloader and runtime)", "version": "6.22.3",
         "sha256": "3" * 64, "url": "https://files.pythonhosted.org/packages/63/41/f9/pyinstaller-6.22.3.tar.gz"},
        {"asset": "evil.tar.gz", "kind": "registry-file", "name": "evil", "version": "1", "sha256": "4" * 64, "url": "https://example.com/evil.tar.gz"}]}
    doc = SRC.application_registry_index(app)
    assert [(p["registry"], p["source"], p["files"][0]["name"]) for p in doc["packages"]] == [
        ("crates.io", "selectors", "selectors-0.36.1.crate"), ("pypi", "pyinstaller", "pyinstaller-6.22.3.tar.gz"), (None, "evil", "evil.tar.gz")]
    pypi = {"urls": [{"filename": "pyinstaller-6.22.3.tar.gz", "digests": {"sha256": "3" * 64}}]}
    asked = []
    good, probs = SRC.verified_assets(app, tools={}, get_json=lambda url: asked.append(url) or pypi)
    assert asked == ["https://pypi.org/pypi/pyinstaller/6.22.3/json"]
    assert good == {"pyinstaller-6.22.3.tar.gz": "3" * 64}, "the crate has no crates.io record here; the unknown host fails closed"
    assert any("unknown registry None" in p and "fails closed" in p for p in probs)


def test_the_watch_has_no_name_or_extension_exemption():
    text = (ROOT / "scripts" / "release" / "publish.py").read_text()
    assert 'if name in upstream and asset.get("digest") == "sha256:" + upstream[name]:' in text
    assert "-sources-index.json" not in text and ".orig." not in text, "an index is recognised by its schema; no file name is exempt"
