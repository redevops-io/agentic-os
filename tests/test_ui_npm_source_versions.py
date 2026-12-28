"""Every npm package in the Projects UI bundle is named at its exact version, with its registry tarball and integrity, from the package-lock.json
the bundle was built from, never "version unknown"; and the installer tools' parts are offered with one address and the sha256 of its bytes.

scheduler lost its version because packaging/sbom/jsscan.py reads only what the minified bundle shows, and scheduler's licence banner carries no
version string (React's and ReactDOM's have one nearby). packaging/sbom/analyze.py now takes the version, tarball and integrity of every package it
finds from the vendored lock (packaging/ui-bundle-source.json package_lock_path), but only when the lock is the recorded one and the shipped UI files
are the recorded ones; a banner that disagrees with the lock, or a package the lock does not ship, is a problem (the SBOM step fails)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PK = ROOT / "packaging"
UI = ROOT / "agentic_os" / "projects_ui"
REC = json.loads((PK / "ui-bundle-source.json").read_text(encoding="utf-8"))
GEN = PK / "sbom" / "generate_source_offer.py"
sys.path.insert(0, str(PK))
from sbom import analyze, generate_sbom  # noqa: E402
from sbom.archive import Archive  # noqa: E402

SCHEDULER = {"version": "0.23.2", "resolved": "https://registry.npmjs.org/scheduler/-/scheduler-0.23.2.tgz",
             "integrity": "sha512-UOShsPwz7NrMUqhR6t0hWjFduvOzbtv7toDH1/hIrfRNIDBnnBWd0CwJTGvTpngVlmwGCdP9/Zl/tVrDqcuYzQ=="}


class Files(Archive):
    """A PyInstaller archive whose PKG holds only the UI files given ({relative path: bytes})."""

    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.pkg = [f"agentic_os/projects_ui/{rel}" for rel in files]
        self.pyz, self.source = [], "test"

    def read(self, name):
        return self.files.get(name.split("projects_ui/", 1)[1])

    @property
    def has_bytes(self):
        return True


def _shipped() -> dict[str, bytes]:
    return {rel: (UI / rel).read_bytes() for rel in REC["files"]}


def _npm(res) -> dict:
    return {k: c for k, c in res.comps.items() if k.startswith("npm:")}


# ── the lock ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_vendored_lock_is_the_recorded_package_lock_of_the_source_commit():
    p = ROOT / REC["package_lock_path"]
    raw = p.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == REC["package_lock_sha256"]
    assert hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() == REC["package_lock_git_blob"]     # git's blob id of the file
    assert REC["source_commit"][:8] in p.name, "re-pin: vendor the new commit's package-lock.json"


@pytest.mark.skipif(not (UI / "index.html").exists(), reason="the pinned UI is unpacked by scripts/fetch_projects_ui.py")
def test_every_npm_package_of_the_shipped_bundle_has_its_exact_version_tarball_and_integrity():
    res = analyze.analyze(Files(_shipped()), {})
    assert res.problems == []
    npm = _npm(res)
    assert sorted(npm) == ["npm:react", "npm:react-dom", "npm:scheduler"]
    for c in npm.values():
        assert c.version and c.purl == f"pkg:npm/{c.name}@{c.version}" and not c.limitations
        assert c.props["redevops:npm-resolved"] == f"https://registry.npmjs.org/{c.name}/-/{c.name}-{c.version}.tgz"
        assert c.props["redevops:npm-integrity"].startswith("sha512-")
    s = npm["npm:scheduler"]
    assert (s.version, s.props["redevops:npm-resolved"], s.props["redevops:npm-integrity"]) == tuple(SCHEDULER.values())


def _fake_root(tmp_path: Path, packages: dict, files: dict[str, bytes]) -> tuple[dict, Path]:
    lock = json.dumps({"lockfileVersion": 3, "packages": {"": {"name": "x"}, **packages}}).encode()
    (tmp_path / "lock.json").write_bytes(lock)
    rec = {"package_lock_path": "lock.json", "package_lock_sha256": hashlib.sha256(lock).hexdigest(),
           "files": {rel: hashlib.sha256(b).hexdigest() for rel, b in files.items()}}
    return rec, tmp_path


BANNER = b"/**\n * @license React\n * scheduler.production.min.js\n *\n * licensed under the MIT license found in the\n */var a=1;"


def test_the_lock_is_used_only_for_the_files_it_was_recorded_with(tmp_path):
    files = {"index.html": b"<html>", "assets/index-x.js": BANNER}
    rec, root = _fake_root(tmp_path, {"node_modules/scheduler": SCHEDULER, "node_modules/vite": {"version": "5.0.0", "dev": True}}, files)
    lock, why, probs = analyze.ui_lock_packages(rec, {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}, root)
    assert why == "" and probs == [] and sorted(lock) == ["scheduler", "vite"]            # npm's dev flag is about the install, not the bundle
    other = {"index.html": hashlib.sha256(b"<html>").hexdigest(), "assets/index-x.js": "0" * 64}
    assert analyze.ui_lock_packages(rec, other, root)[0] is None                           # another bundle: its lock is not this one
    extra = {**{k: hashlib.sha256(v).hexdigest() for k, v in files.items()}, "assets/other.js": "1" * 64}
    assert analyze.ui_lock_packages(rec, extra, root)[0] is None                           # a script the record does not name
    assert analyze.ui_lock_packages(rec, {}, root)[1].startswith("the UI files were not read")
    lock_bad = dict(rec, package_lock_sha256="0" * 64)
    assert analyze.ui_lock_packages(lock_bad, other, root)[2]                              # a vendored lock that is not the recorded one: a problem
    assert analyze.ui_lock_packages(dict(rec, package_lock_path="nope.json"), other, root)[2]
    two = _fake_root(tmp_path, {"node_modules/scheduler": SCHEDULER, "packages/w/node_modules/scheduler": dict(SCHEDULER, version="0.20.0", dev=True)}, files)
    assert analyze.ui_lock_packages(two[0], {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}, two[1])[0]["scheduler"] is None
    (tmp_path / "v1.json").write_bytes(b'{"lockfileVersion": 1, "dependencies": {}}')
    v1 = dict(rec, package_lock_path="v1.json", package_lock_sha256=hashlib.sha256((tmp_path / "v1.json").read_bytes()).hexdigest())
    assert "not a lockfileVersion 2 or 3" in analyze.ui_lock_packages(v1, {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}, root)[2][0]


def test_a_banner_that_disagrees_with_the_lock_or_a_package_it_does_not_ship_is_a_problem(tmp_path, monkeypatch):
    files = {"index.html": b"<html>", "assets/index-x.js": BANNER + b"/*! leftpad v1.0.0 | MIT */"}
    rec, root = _fake_root(tmp_path, {"node_modules/scheduler": SCHEDULER}, files)
    monkeypatch.setattr(analyze, "ui_lock_packages", lambda r, s, _f=analyze.ui_lock_packages: _f(rec, s, root))
    res = analyze.analyze(Files(files), {})
    assert res.problems == ["npm:leftpad: found in the bundle but not in its package-lock.json"]
    assert _npm(res)["npm:scheduler"].version == "0.23.2"
    monkeypatch.undo()
    rec2, root2 = _fake_root(tmp_path, {"node_modules/scheduler": SCHEDULER, "node_modules/leftpad": {"version": "1.0.1"}}, files)
    monkeypatch.setattr(analyze, "ui_lock_packages", lambda r, s, _f=analyze.ui_lock_packages: _f(rec2, s, root2))
    res = analyze.analyze(Files(files), {})
    assert res.problems == ["npm:leftpad: the bundle says version 1.0.0, its package-lock.json 1.0.1"]
    left = _npm(res)["npm:leftpad"]
    assert left.version == "1.0.0" and "redevops:npm-resolved" not in left.props and "redevops:npm-integrity" not in left.props
    monkeypatch.undo()
    rec3, root3 = _fake_root(tmp_path, {"node_modules/scheduler": SCHEDULER, "node_modules/x/node_modules/scheduler": dict(SCHEDULER, version="0.1.0"),
                                        "node_modules/leftpad": {"version": "1.0.0"}}, files)
    monkeypatch.setattr(analyze, "ui_lock_packages", lambda r, s, _f=analyze.ui_lock_packages: _f(rec3, s, root3))
    res = analyze.analyze(Files(files), {})
    assert res.problems == ["npm:scheduler: its package-lock.json holds more than one version of it, so the bundle's copy cannot be named"]
    assert _npm(res)["npm:scheduler"].version is None


def test_a_lock_problem_fails_the_sbom_step(tmp_path, monkeypatch):
    (tmp_path / "listing.txt").write_text("Contents of 'x' (PKG/CArchive):\n sidecar_main\n agentic_os/projects_ui/assets/index-x.js\n PYZ.pyz\n\n"
                                          "Contents of 'PYZ.pyz' (PYZ):\n os\n")
    (tmp_path / "inv.json").write_text("{}")
    (tmp_path / "facts.json").write_text(json.dumps({"python_version": "3.12.10", "ui_js": [{"name": "scheduler", "version": None}]}))
    args = ["--pkg-listing", str(tmp_path / "listing.txt"), "--inventory-json", str(tmp_path / "inv.json"), "--facts", str(tmp_path / "facts.json"),
            "--out", str(tmp_path / "out")]
    monkeypatch.setattr(analyze, "ui_lock_packages", lambda r, s: (None, "x", ["ui-bundle: the vendored npm lock is not the recorded one"]))
    assert generate_sbom.main(args) == 1


def test_the_windows_interpreter_version_is_decoded_from_the_dll_file_version():
    v = analyze.cpython_dll_version
    assert v("3.12.10150.1013") == "3.12.10" and v("3.14.2150") == "3.14.2" and v("3.13.0101.1013") == "3.13.0a1" and v("3.13.0123") == "3.13.0rc3"
    assert v("3.12.10") is None and v("3.12.10151") is None and v("") is None


def test_without_an_applicable_lock_the_version_stays_unasserted_and_says_why(tmp_path, monkeypatch):
    files = {"index.html": b"<html>", "assets/index-x.js": BANNER}
    rec, root = _fake_root(tmp_path, {"node_modules/scheduler": SCHEDULER}, {"index.html": b"other"})
    monkeypatch.setattr(analyze, "ui_lock_packages", lambda r, s, _f=analyze.ui_lock_packages: _f(rec, s, root))
    res = analyze.analyze(Files(files), {})
    s = _npm(res)["npm:scheduler"]
    assert res.problems == [] and s.version is None and "redevops:npm-resolved" not in s.props
    assert any("not taken from the UI's package-lock.json" in x for x in res.comps["ui-bundle"].limitations)


# ── the source offer ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _comp(name, version, props=None):
    c = {"type": "library", "name": name, "properties": [{"name": "redevops:key", "value": f"npm:{name}"}] +
         [{"name": k, "value": v} for k, v in (props or {}).items()]}
    if version:
        c.update(version=version, purl=f"pkg:npm/{name}@{version}")
    return c


def _offer(tmp_path, comps, sources=None, installer=None, platform=None):
    sbom = {"serialNumber": "urn:uuid:t", "specVersion": "1.5",
            "metadata": {"component": {"properties": [{"name": "redevops:source-commit", "value": "a" * 40}]}}, "components": comps}
    (tmp_path / "sbom.json").write_text(json.dumps(sbom))
    (tmp_path / "src.json").write_text(json.dumps({"components": sources or {}}))
    args = [sys.executable, "-I", str(GEN), "--sbom", str(tmp_path / "sbom.json"), "--out", str(tmp_path / "O.md"), "--sources", str(tmp_path / "src.json")]
    if installer is not None:
        (tmp_path / "inst.json").write_text(json.dumps(installer))
        args += ["--installer-components", str(tmp_path / "inst.json")]
    if platform:
        args += ["--platform", platform]
    r = subprocess.run(args, capture_output=True, text=True, cwd=str(tmp_path))
    out = tmp_path / ("O.md" if (tmp_path / "O.md").exists() else "O.md.partial")
    return r, out.read_text(encoding="utf-8") if out.exists() else ""


LOCK_PROPS = {"redevops:npm-resolved": SCHEDULER["resolved"], "redevops:npm-integrity": SCHEDULER["integrity"]}


def test_the_offer_names_the_locked_tarball_and_never_a_reference_of_another_version(tmp_path):
    r, text = _offer(tmp_path, [_comp("scheduler", "0.23.2", LOCK_PROPS)])
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"| scheduler | 0.23.2 | none read | {SCHEDULER['resolved']} | {SCHEDULER['integrity']} |" in text
    stale = {"npm:scheduler": {"name": "scheduler", "version": "0.20.0", "source": {"type": "npm-tarball", "url": "https://registry.npmjs.org/scheduler/-/scheduler-0.20.0.tgz", "integrity": "sha512-x"}}}
    r, text = _offer(tmp_path, [_comp("scheduler", "0.23.2", LOCK_PROPS)], sources=stale)
    assert r.returncode == 0 and "scheduler-0.20.0" not in text and SCHEDULER["resolved"] in text
    r, text = _offer(tmp_path, [_comp("scheduler", "0.23.2")], sources=stale)            # no lock facts and only another version's reference
    assert r.returncode == 1 and "npm:scheduler" in r.stdout and "scheduler-0.20.0" not in text
    r, text = _offer(tmp_path, [_comp("scheduler", None)], sources=stale)
    assert "- scheduler (version unknown) (none read): version unknown: neither the bundle nor the UI's package-lock.json names it" in text


def test_a_collected_reference_that_is_not_the_lock_is_a_problem(tmp_path):
    other = {"npm:scheduler": {"name": "scheduler", "version": "0.23.2", "source": {"type": "npm-tarball", "url": SCHEDULER["resolved"], "integrity": "sha512-other"}}}
    r, _ = _offer(tmp_path, [_comp("scheduler", "0.23.2", LOCK_PROPS)], sources=other)
    assert r.returncode == 1 and "names another tarball or integrity than the UI's package-lock.json" in r.stdout
    same = {"npm:scheduler": {"name": "scheduler", "version": "0.23.2", "source": {"type": "npm-tarball", "url": SCHEDULER["resolved"],
                                                                                     "integrity": SCHEDULER["integrity"], "sha1": "414ba64a"}}}
    assert _offer(tmp_path, [_comp("scheduler", "0.23.2", LOCK_PROPS)], sources=same)[0].returncode == 0


def test_the_installer_tools_parts_carry_one_address_and_its_sha256(tmp_path):
    inst = json.loads((PK / "source-offer" / "installer-components.json").read_text(encoding="utf-8"))
    r, text = _offer(tmp_path, [_comp("scheduler", "0.23.2", LOCK_PROPS)], installer=inst, platform="windows")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "| component | version | declared licence | in | source | sha256 | evidence |" in text
    for x in inst["platforms"]["windows"]["components"]:
        assert f"| {x['source']} | {x['sha256']} |" in text
    inst["platforms"]["windows"]["components"][0]["source"] += " (also somewhere else)"
    del inst["platforms"]["windows"]["components"][1]["sha256"]
    r, _ = _offer(tmp_path, [_comp("scheduler", "0.23.2", LOCK_PROPS)], installer=inst, platform="windows")
    assert r.returncode == 1 and r.stdout.count("needs one https source address and the sha256") == 2


def test_the_collector_refuses_a_registry_answer_that_is_not_the_lock(monkeypatch, tmp_path):
    sys.path.insert(0, str(PK / "tools"))
    import collect_source_refs as C
    reg = {"dist": {"tarball": SCHEDULER["resolved"], "integrity": SCHEDULER["integrity"], "shasum": "414ba64a3b282892e944cf2108ecc078d115cdc3"}}
    monkeypatch.setattr(C, "get_json", lambda url: reg)
    sbom = {"components": [dict(_comp("scheduler", "0.23.2", LOCK_PROPS), type="library")]}
    (tmp_path / "s.json").write_text(json.dumps(sbom))
    monkeypatch.setattr(sys, "argv", ["c", "--sbom", str(tmp_path / "s.json"), "--out", str(tmp_path / "o.json")])
    assert C.main() == 0
    assert json.loads((tmp_path / "o.json").read_text())["components"]["npm:scheduler"]["source"]["url"] == SCHEDULER["resolved"]
    reg["dist"]["integrity"] = "sha512-other"
    assert C.main() == 0
    ent = json.loads((tmp_path / "o.json").read_text())["components"]["npm:scheduler"]
    assert "source" not in ent and "the UI's package-lock.json names" in ent["unresolved"]
