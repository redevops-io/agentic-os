"""Owner ruling 2026-12-26 (host exact copies): the exact source of every copyleft component an installer ships is also hosted on the GitHub Release
of that version, and SOURCE-OFFER.md names the hosted copy (file and digest) next to upstream.

* packaging/sbom/generate_source_offer.py writes the table "Exact source copies hosted with this version" in section 2;
* scripts/release/third_party_copies.py downloads exactly those files, checks them against the offer, and adds them to the group's source index;
* packaging/sbom/ubuntu_sources.py anchors such a copy (origin "registry") to the registry's own record;
* scripts/release/source_gate.py checks a non-bundle group's copies against its manifest; release_manifest.py lets the windows group take the copies
  artifact, and nothing else, from native-packaging.yml.
Offline: every download and registry answer is faked.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_source_offer_shipped as SO  # noqa: E402  (its build-shaped SBOM and generator runner)


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


C = _load("third_party_copies", ROOT / "scripts" / "release" / "third_party_copies.py")
TP, U = C.TP, C.U
G = _load("source_gate", ROOT / "scripts" / "release" / "source_gate.py")
RM = _load("release_manifest", ROOT / "scripts" / "release" / "release_manifest.py")
GEN = SO.offer_mod

CERTIFI = "035c1e85572b141bf1c3a3eff0e33a8eb74917522f2559075ff8d2fea780a1ae"


def _offer(tmp_path, platform="windows"):
    r, out = SO._run(tmp_path, "--platform", platform)
    assert r.returncode == 0, r.stdout + r.stderr
    return out.read_text(encoding="utf-8")


def _hosted(text):
    comps, probs, _ = TP.parse_offer(text)
    assert probs == []
    return [c for c in comps if c["section"] == "hosted"], [c for c in comps if c["section"] in (2, 3)]


# ── the offer names the hosted copies ───────────────────────────────────────────────────────────────────────────────────────────────

def test_the_offer_names_a_hosted_copy_of_every_copyleft_component_and_of_no_other(tmp_path):
    hosted, rows = _hosted(_offer(tmp_path))
    by = {(h["name"], h["version"]): h for h in hosted}
    for c in rows:
        copyleft = bool(TP.COPYLEFT.search(c["licence"]))
        assert ((c["name"], c["version"]) in by) == copyleft, (c["name"], c["licence"])
        if copyleft:
            assert by[(c["name"], c["version"])]["digest"] == c["digest"]          # the hosted file is the upstream file the row names
    files = {h["name"]: h["file"] for h in hosted}
    assert files["cssparser"] == "cssparser-0.36.0.crate" and files["certifi"] == files["Mozilla CA certificate bundle (certifi/cacert.pem)"] == \
        "certifi-2026.10.19.tar.gz"
    assert files["PyInstaller (bootloader + runtime modules + runtime hooks)"] == "pyinstaller-6.22.3.tar.gz"
    nsis = next(h for h in hosted if h["name"].startswith("NSIS"))
    wix = next(h for h in hosted if h["name"].startswith("WiX"))
    assert nsis["file"] == "nsis-3.11-src.tar.bz2" and wix["file"] == "wix3-wix3141rtm.tar.gz"                  # CPL-1.0, MS-RL (section 3)
    assert not any(h["name"].startswith("nsis_tauri_utils") or h["name"] == "click" for h in hosted)               # MIT/Apache, BSD: not hosted


def test_an_ubuntu_runtime_library_names_every_file_of_its_exact_source_version(tmp_path, monkeypatch):
    sbom = SO._sbom(tmp_path)
    bom = json.loads(sbom.read_text(encoding="utf-8"))
    bom["components"].append(SO._c("gcc-runtime:libgcc_s.so.1", "libgcc_s.so.1", None, typ="library"))
    sbom.write_text(json.dumps(bom), encoding="utf-8")
    monkeypatch.setattr(GEN, "host_package_sources", lambda path, comps: {"gcc-runtime:libgcc_s.so.1": {
        "package": "libgcc-s1", "version": "14.2.0-4ubuntu2~24.04.1", "arch": "amd64", "source": "gcc-14", "source_version": "14.2.0-4ubuntu2~24.04.1",
        "sha256": "aa" * 32}})
    asked = []
    files = [{"name": "gcc-14_14.2.0-4ubuntu2~24.04.1.dsc", "sha256": "11" * 32}, {"name": "gcc-14_14.2.0.orig.tar.gz", "sha256": "22" * 32}]
    monkeypatch.setattr(GEN, "ubuntu_files", lambda s, v: asked.append((s, v)) or files)
    out = tmp_path / "o.md"
    assert GEN.main(["--sbom", str(sbom), "--out", str(out), "--platform", "linux", "--host-packages", "auto"]) == 0
    hosted, _ = _hosted(out.read_text(encoding="utf-8"))
    assert asked == [("gcc-14", "14.2.0-4ubuntu2~24.04.1")]
    assert [(h["file"], h["digest"]) for h in hosted if h["name"] == "libgcc_s.so.1"] == [
        ("gcc-14_14.2.0-4ubuntu2_24.04.1.dsc", "11" * 32), ("gcc-14_14.2.0.orig.tar.gz", "22" * 32)]       # release-asset names: ~ becomes _
    # the archive cannot be read: the offer is not finished (SOURCE-OFFER.md.partial, the build fails)
    monkeypatch.setattr(GEN, "ubuntu_files", lambda s, v: (_ for _ in ()).throw(OSError("offline")))
    assert GEN.main(["--sbom", str(sbom), "--out", str(out), "--platform", "linux", "--host-packages", "auto"]) == 1
    assert not out.exists() and out.with_name("o.md.partial").exists()


def test_a_copyleft_component_without_a_digest_cannot_be_hosted_and_the_offer_is_not_finished(tmp_path):
    sbom = SO._sbom(tmp_path)
    bom = json.loads(sbom.read_text(encoding="utf-8"))
    bom["components"].append(SO._c("cargo:nodigest@1.0.0", "nodigest", "1.0.0", licence="MPL-2.0", purl="pkg:cargo/nodigest@1.0.0"))
    sbom.write_text(json.dumps(bom), encoding="utf-8")
    r, out = SO._run(tmp_path, "--platform", "macos", sbom=sbom)
    assert r.returncode == 1 and "nodigest 1.0.0: a copyleft component whose hosted exact-source copy cannot be named" in r.stdout


# ── staging the copies ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, data):
        self.b = io.BytesIO(data)

    def read(self, n=-1):
        return self.b.read(n)


class FakeHttp:
    def __init__(self, files):
        self.files, self.asked = files, []

    def _do(self, url, read, method="GET", headers=None, timeout=None):
        self.asked.append(url)
        if url not in self.files:
            raise TP.NotServed(url, 404)
        return read(_Resp(self.files[url]))


def _offer_with(rows_tp, rows_hosted):
    text = (SO.ROOT / "tests" / "fixtures" / "third_party_sources" / "offer.md").read_text(encoding="utf-8")
    comps, _, _ = TP.parse_offer(text)
    start = text.index("## 2.")
    end = text.index("## 3.")
    body = ["## 2. Third-party components shipped inside the sidecar and the launcher", "", f"### Rust crates (launcher) ({len(rows_tp)})", "",
            "| component | version | declared licence | source | sha256 / integrity |", "|---|---|---|---|---|", *rows_tp, "",
            f"### Exact source copies hosted with this version ({len(rows_hosted)})", "",
            "| component | version | licence | hosted file | sha256 / integrity |", "|---|---|---|---|---|", *rows_hosted, "", ""]
    return text[:start] + "\n".join(body) + text[end:]


CRATE = b"crate bytes"
CRATE_SHA = hashlib.sha256(CRATE).hexdigest()


def test_stage_downloads_exactly_the_named_copies_and_indexes_them(tmp_path):
    offer = _offer_with([f"| selectors | 0.36.1 | MPL-2.0 | https://crates.io/api/v1/crates/selectors/0.36.1/download | {CRATE_SHA} |"],
                        [f"| selectors | 0.36.1 | MPL-2.0 | selectors-0.36.1.crate | {CRATE_SHA} |"])
    http = FakeHttp({"https://static.crates.io/crates/selectors/selectors-0.36.1.crate": CRATE})
    doc = C.stage({"App.deb": {"sha256": "ab" * 32, "texts": [offer]}}, tmp_path / "out", http=http, fetch_ubuntu=lambda *a: pytest.fail("no ubuntu"))
    assert (tmp_path / "out" / "selectors-0.36.1.crate").read_bytes() == CRATE
    pkg = next(p for p in doc["packages"] if p["source"] == "selectors")
    assert pkg["origin"] == "registry" and pkg["registry"] == "crates.io" and pkg["artifacts"] == ["ab" * 32] and pkg["components"] == ["selectors"]
    assert pkg["files"] == [{"name": "selectors-0.36.1.crate", "asset": "selectors-0.36.1.crate", "sha256": CRATE_SHA, "size": len(CRATE),
                             "url": "https://static.crates.io/crates/selectors/selectors-0.36.1.crate"}]
    assert U.verify(doc, tmp_path / "out") == []
    # other bytes at the address: refused, nothing kept
    http = FakeHttp({"https://static.crates.io/crates/selectors/selectors-0.36.1.crate": b"tampered"})
    with pytest.raises(C.Refused, match="not the exact source"):
        C.stage({"App.deb": {"sha256": None, "texts": [offer]}}, tmp_path / "out2", http=http)
    assert not list((tmp_path / "out2").iterdir())


def test_stage_refuses_a_hosted_row_that_is_not_the_rows_source(tmp_path):
    offer = _offer_with([f"| selectors | 0.36.1 | MPL-2.0 | https://crates.io/api/v1/crates/selectors/0.36.1/download | {CRATE_SHA} |"],
                        [f"| selectors | 0.36.1 | MPL-2.0 | selectors-0.36.1.crate | {'0' * 64} |"])
    with pytest.raises(C.Refused, match="not the one the offer's source row gives"):
        C.stage({"a": {"sha256": None, "texts": [offer]}}, tmp_path / "o", http=FakeHttp({}))
    offer = _offer_with([f"| selectors | 0.36.1 | MPL-2.0 | https://crates.io/api/v1/crates/selectors/0.36.1/download | {CRATE_SHA} |"],
                        [f"| selectors | 0.36.1 | MPL-2.0 | other.crate | {CRATE_SHA} |"])
    with pytest.raises(C.Refused, match="not selectors-0.36.1.crate"):
        C.stage({"a": {"sha256": None, "texts": [offer]}}, tmp_path / "o", http=FakeHttp({}))
    offer = _offer_with([f"| selectors | 0.36.1 | MPL-2.0 | https://crates.io/api/v1/crates/selectors/0.36.1/download | {CRATE_SHA} |"],
                        [f"| ghost | 1.0 | MPL-2.0 | ghost-1.0.crate | {CRATE_SHA} |"])
    with pytest.raises(C.Refused, match="lists 0 times"):
        C.stage({"a": {"sha256": None, "texts": [offer]}}, tmp_path / "o", http=FakeHttp({}))


def test_stage_takes_every_file_of_an_ubuntu_source_version_and_merges_into_an_existing_index(tmp_path):
    url = "https://launchpad.net/ubuntu/+source/gcc-14/14.2.0-4ubuntu2~24.04.1"
    files = [("gcc-14_14.2.0-4ubuntu2_24.04.1.dsc", "11" * 32), ("gcc-14_14.2.0.orig.tar.gz", "22" * 32)]
    # two libraries of one source version: their cells are notes on the shipped files and differ; the source is staged once
    offer = _offer_with([f"| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 | {url} | Ubuntu source package gcc-14 x; a |",
                         f"| libstdc++.so.6 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 | {url} | Ubuntu source package gcc-14 x; b |"],
                        [f"| {n} | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 | {f} | {s} |"
                         for n in ("libgcc_s.so.1", "libstdc++.so.6") for f, s in files])
    recs = [{"name": f.replace("_24.04.1", "~24.04.1"), "asset": f, "sha256": s, "size": 1, "url": "https://launchpad.net/x"} for f, s in files]
    existing = {"schema": U.SCHEMA, "artifacts": [{"name": "railsapps_amd64.snap", "sha256": "cd" * 32}], "packages": [
        {"source": "gcc-14", "version": "14.2.0-4ubuntu2~24.04.1", "origin": "ubuntu-archive", "binaries": ["libatomic1"], "artifacts": ["cd" * 32],
         "files": recs}]}
    doc = C.stage({"railsapps_amd64.snap": {"sha256": "cd" * 32, "texts": [offer]}}, tmp_path / "o", existing, http=FakeHttp({}),
                  fetch_ubuntu=lambda s, v, out: recs)
    assert len(doc["packages"]) == 1 and doc["packages"][0]["binaries"] == ["libatomic1"]       # already there: not listed twice
    assert doc["packages"][0]["components"] == ["libgcc_s.so.1", "libstdc++.so.6"]
    # an offer that does not name every file of the version
    offer = _offer_with([f"| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 | {url} | Ubuntu source package gcc-14 x |"],
                        [f"| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 | {files[0][0]} | {files[0][1]} |"])
    with pytest.raises(C.Refused, match="not every file the archive publishes"):
        C.stage({"a": {"sha256": None, "texts": [offer]}}, tmp_path / "o2", http=FakeHttp({}), fetch_ubuntu=lambda s, v, out: recs)


# ── a hosted copy is upstream's own file ────────────────────────────────────────────────────────────────────────────────────────────

def _pkg(registry, source, version, f):
    return {"source": source, "version": version, "origin": "registry", "registry": registry, "files": [f]}


def test_a_registry_copy_is_anchored_to_the_registrys_own_record(tmp_path):
    crate = _pkg("crates.io", "selectors", "0.36.1", {"name": "selectors-0.36.1.crate", "sha256": CRATE_SHA})
    index = (json.dumps({"name": "selectors", "vers": "0.36.0", "cksum": "0" * 64}) + "\n" +
             json.dumps({"name": "selectors", "vers": "0.36.1", "cksum": CRATE_SHA}) + "\n").encode()
    got = []
    get = lambda url: got.append(url) or index                                                    # noqa: E731
    assert U.registry_problems(crate, get=get) == [] and got == ["https://index.crates.io/se/le/selectors"]
    assert U.registry_problems(dict(crate, files=[{"name": "selectors-0.36.1.crate", "sha256": "f" * 64}]), get=get)
    sdist = _pkg("pypi", "certifi", "2026.10.19", {"name": "certifi-2026.10.19.tar.gz", "sha256": CERTIFI})
    pypi = {"urls": [{"filename": "certifi-2026.10.19.tar.gz", "digests": {"sha256": CERTIFI}}]}
    assert U.registry_problems(sdist, get_json=lambda url: pypi) == []
    assert U.registry_problems(sdist, get_json=lambda url: {"urls": []})
    integ = "sha512-" + base64.b64encode(hashlib.sha512(b"t").digest()).decode()
    npm = _pkg("npm", "x", "1.0.0", {"name": "x-1.0.0.tgz", "sha256": "a" * 64, "integrity": integ, "url": "https://registry.npmjs.org/x/-/x-1.0.0.tgz"})
    assert U.registry_problems(npm, get_json=lambda url: {"dist": {"integrity": integ, "tarball": "https://registry.npmjs.org/x/-/x-1.0.0.tgz"}}) == []
    assert U.registry_problems(npm, get_json=lambda url: {"dist": {"integrity": "sha512-x", "tarball": "https://registry.npmjs.org/x/-/x-1.0.0.tgz"}})
    inst = json.loads((ROOT / "packaging" / "source-offer" / "installer-components.json").read_text(encoding="utf-8"))
    wix = next(x for x in inst["platforms"]["windows"]["components"] if x["name"].startswith("WiX"))
    pinned = _pkg("url", "WiX", "3.14.1", {"name": "wix3-wix3141rtm.tar.gz", "sha256": wix["sha256"], "url": wix["source"]})
    assert U.registry_problems(pinned) == []
    assert U.registry_problems(dict(pinned, files=[dict(pinned["files"][0], sha256="0" * 64)]))
    assert "fails closed" in U.registry_problems(_pkg("elsewhere", "a", "1", {"name": "a", "sha256": "0" * 64}))[0]
    # anchor_problems sends origin registry here, so the release privacy scan skips only checked upstream bytes
    assert U.verified_sha256s({"schema": U.SCHEMA, "packages": [sdist]}, tools={}, get_json=lambda url: pypi) == ({CERTIFI}, [])


def test_verify_checks_an_npm_copys_bytes_against_its_integrity(tmp_path):
    (tmp_path / "x-1.0.0.tgz").write_bytes(b"t")
    f = {"name": "x-1.0.0.tgz", "asset": "x-1.0.0.tgz", "sha256": hashlib.sha256(b"t").hexdigest(), "size": 1,
         "integrity": "sha512-" + base64.b64encode(hashlib.sha512(b"t").digest()).decode()}
    doc = {"schema": U.SCHEMA, "packages": [_pkg("npm", "x", "1.0.0", f)]}
    assert U.verify(doc, tmp_path) == []
    doc["packages"][0]["files"][0] = dict(f, integrity="sha512-AAAA")
    assert any("integrity" in p for p in U.verify(doc, tmp_path))


# ── the release: a non-bundle group's copies, and where the windows group may take them from ───────────────────────────────────────

def test_a_non_bundle_groups_copies_match_its_index_and_manifest(tmp_path):
    (tmp_path / "selectors-0.36.1.crate").write_bytes(CRATE)
    index = {"schema": U.SCHEMA, "artifacts": [], "packages": [_pkg("crates.io", "selectors", "0.36.1", {
        "name": "selectors-0.36.1.crate", "asset": "selectors-0.36.1.crate", "sha256": CRATE_SHA, "size": len(CRATE)})]}
    (tmp_path / "linux-deb-third-party-sources-index.json").write_text(json.dumps(index), encoding="utf-8")
    g = {"artifacts": [{"file": "App.deb", "role": "installer"}, {"file": "linux-deb-third-party-sources-index.json", "role": "source-index"},
                       {"file": "selectors-0.36.1.crate", "role": "source", "sha256": CRATE_SHA, "size": len(CRATE)}]}
    assert G.copies_problems("linux-deb", g, tmp_path) == []
    assert G.copies_problems("linux-deb", {"artifacts": g["artifacts"][:1]}, tmp_path) == []                       # no copies at all: nothing here
    assert G.copies_problems("linux-deb", {"artifacts": [g["artifacts"][0], g["artifacts"][2]]}, tmp_path)          # copies without their index
    extra = dict(g, artifacts=g["artifacts"] + [{"file": "stray.tar.gz", "role": "source", "sha256": "0" * 64, "size": 1}])
    assert any("stray.tar.gz has role source but is not in the source index" in p for p in G.copies_problems("linux-deb", extra, tmp_path))
    (tmp_path / "selectors-0.36.1.crate").write_bytes(b"other")
    assert any("differs from the index" in p for p in G.copies_problems("linux-deb", g, tmp_path))
    assert G.copies_problems("snap", g, tmp_path) == []                                                            # bundle groups: bundle_problems


def test_the_windows_group_takes_only_the_copies_artifact_from_native_packaging():
    assert RM.copies_only("windows", "native-packaging.yml", ["third-party-sources"])
    assert not RM.copies_only("windows", "native-packaging.yml", ["third-party-sources", "redevops-windows-2022"])
    assert not RM.copies_only("windows", "native-packaging.yml", ["redevops-windows-2022"])
    assert not RM.copies_only("linux-deb", "snap-railsapps.yml", ["third-party-sources"])
    run = {"id": 1, "status": "completed", "conclusion": "success", "path": ".github/workflows/native-packaging.yml", "event": "push",
           "head_branch": "main", "head_sha": "c" * 40}

    class Git:
        def published(self, c):
            return True

        def names(self):
            return ["origin/main"]
    assert RM.run_problems("windows", "native-packaging.yml", "1", run, "c" * 40, "", Git(), "third-party-sources") == []
    # redevops-windows-2022 is not a hosted-copies artifact; it is the windows x64 SBOM's (SBOM_WORKFLOWS, tests/test_release_manifest.py), checked as a Linux run
    assert RM.run_problems("windows", "native-packaging.yml", "1", run, "c" * 40, "", Git(), "redevops-windows-2022") == []
    assert any("come from" in p for p in RM.run_problems("windows", "native-packaging.yml", "1", run, "c" * 40, "", Git(), "redevops-ubuntu-24.04"))
    wf = (ROOT / ".github" / "workflows" / "release-publish.yml").read_text(encoding="utf-8")
    assert '--artifact "$artifact"' in wf


def _steps(wf, job):
    return yaml.safe_load((ROOT / ".github" / "workflows" / wf).read_text(encoding="utf-8"))["jobs"][job]["steps"]


@pytest.mark.parametrize("wf,job,index", [
    ("snap-railsapps.yml", "snap-sources", "out/snap-sources-index.json"),
    ("native-packaging.yml", "appimage-sources", "out/linux-appimage-sources-index.json"),
])
def test_the_bundle_groups_add_the_copies_to_their_one_source_index_before_it_is_verified(wf, job, index):
    run = "\n".join(str(s.get("run", "")) for s in _steps(wf, job))
    stage = run.index("third_party_copies.py stage")
    assert f"--index {index} --merge" in run[stage:] and run.index("ubuntu_sources.py verify") > stage
    assert run.index("ubuntu_sources.py fetch") < stage


def test_the_other_groups_copies_are_staged_and_verified_in_one_artifact():
    steps = _steps("native-packaging.yml", "third-party-copies")
    run = "\n".join(str(s.get("run", "")) for s in steps)
    for group in ("linux-deb", "macos-dmg", "windows"):
        assert f"stage {group} " in run
    assert "third_party_copies.py stage" in run and "ubuntu_sources.py verify" in run and "--online" in run
    up = next(s for s in steps if "upload-artifact" in str(s.get("uses", "")))
    assert up["with"]["name"] == "third-party-sources"
    assert RM.COPIES_WORKFLOWS == {"windows": {"native-packaging.yml": ("third-party-sources",)}}


def test_one_component_listed_in_two_groups_is_one_hosted_copy(tmp_path):
    row = f"| selectors | 0.36.1 | MPL-2.0 | https://crates.io/api/v1/crates/selectors/0.36.1/download | {CRATE_SHA} |"
    offer = _offer_with([row, row], [f"| selectors | 0.36.1 | MPL-2.0 | selectors-0.36.1.crate | {CRATE_SHA} |"])
    offer = offer.replace("### Rust crates (launcher) (2)", "### Rust crates (launcher) (2)")
    http = FakeHttp({"https://static.crates.io/crates/selectors/selectors-0.36.1.crate": CRATE})
    doc = C.stage({"a": {"sha256": None, "texts": [offer]}}, tmp_path / "o", http=http)
    assert [p["source"] for p in doc["packages"]] == ["selectors"] and http.asked == ["https://static.crates.io/crates/selectors/selectors-0.36.1.crate"]


def test_an_npm_copy_skips_the_privacy_scan_only_when_its_bytes_have_the_registrys_integrity(tmp_path):
    data = b"tarball"
    integ = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
    f = {"name": "x-1.0.0.tgz", "asset": "x-1.0.0.tgz", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "integrity": integ,
         "url": "https://registry.npmjs.org/x/-/x-1.0.0.tgz"}
    doc = {"schema": U.SCHEMA, "packages": [_pkg("npm", "x", "1.0.0", f)]}
    reg = lambda url: {"dist": {"integrity": integ, "tarball": f["url"]}}                         # noqa: E731
    assert U.verified_sha256s(doc, tools={}, get_json=reg)[0] == set()                              # bytes not seen: not skipped
    (tmp_path / "x-1.0.0.tgz").write_bytes(data)
    assert U.verified_sha256s(doc, tools={}, get_json=reg, directory=tmp_path)[0] == {f["sha256"]}
    (tmp_path / "x-1.0.0.tgz").write_bytes(b"other")
    other = dict(f, sha256=hashlib.sha256(b"other").hexdigest())                                    # an index naming other bytes under the real integrity
    assert U.verified_sha256s({"schema": U.SCHEMA, "packages": [_pkg("npm", "x", "1.0.0", other)]}, tools={}, get_json=reg, directory=tmp_path)[0] == set()


