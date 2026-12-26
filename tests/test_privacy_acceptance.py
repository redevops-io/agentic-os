"""Owner-signed acceptance of a published asset's findings in the privacy watch (scripts/release/privacy_acceptance.py, publish.py watch), the
real member paths of findings, and the owner's local denylist report.

Offline: the release is local files, the signer is a THROWAWAY key made here (never the owner's or the release key), and every term, address and
token is made up; tokens are assembled at run time so no secret-shaped text is stored in this file.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "release"))
import privacy_scan as ps  # noqa: E402
import privacy_acceptance as A  # noqa: E402

KEYGEN = shutil.which("ssh-keygen")
TAG = "r0prime-v9.9.7"
REPO = "o/r"
TERM = "zqprivateterm"                                     # stands for a private denylist term
TOKEN = "gh" + "p_" + "Zq9" * 12                           # a made-up token shape (secret.github-token)
COMMIT = "1" * 40
ARCHIVE = "ourrepo-111111111111.tar"
NOTICES = "notices-9.9.7-deb-amd64.tar"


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
publish = _load("publish_for_acceptance", ROOT / "scripts" / "release" / "publish.py")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def tar(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.uname, info.gname, info.mtime = len(data), "root", "root", 0
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


ARCHIVE_BYTES = tar({
    "ourrepo-111111111111/tests/fixture.py": f"HOST = '10.1.2.3'\nTOKEN = '{TOKEN}'\n# written by {TERM}\n".encode(),
    f"ourrepo-111111111111/docs/{TERM}-notes/readme.md": b"mail jdoe@zq-corp-mail.dev\n",
    "ourrepo-111111111111/README.md": b"nothing here\n",
})
NOTICES_BYTES = tar({"usr/share/doc/libzq/copyright": b"Upstream-Contact: Zq Maintainer <maint@zq-upstream-project.org>\n"})
# with the denylist loaded the watch prints a file by a label of its bytes, never its name (privacy_scan.asset_labels)
ARCHIVE_L = "sha256:" + hashlib.sha256(ARCHIVE_BYTES).hexdigest()[:16]
NOTICES_L = "sha256:" + hashlib.sha256(NOTICES_BYTES).hexdigest()[:16]


class Release:
    def __init__(self, tmp: Path):
        self.dir = tmp / "assets"
        self.dir.mkdir()
        self.assets: list[dict] = []

    def asset(self, name: str, data: bytes, digest: str | None = None) -> bytes:
        (self.dir / name).write_bytes(data)
        self.assets.append({"name": name, "size": len(data), "digest": "sha256:" + (digest or sha(data)),
                            "browser_download_url": (self.dir / name).as_uri(), "updated_at": "2026-12-26T00:00:00Z"})
        return data

    def doc(self) -> dict:
        return {"tag_name": TAG, "id": 7, "name": TAG, "body": "sources", "draft": False, "updated_at": "2026-12-26T00:00:00Z", "assets": self.assets}


@pytest.fixture
def rel(tmp_path, monkeypatch):
    r = Release(tmp_path)
    r.asset(ARCHIVE, ARCHIVE_BYTES)
    r.asset(NOTICES, NOTICES_BYTES)
    r.asset("application-sources-index-9.9.7.json", json.dumps({"schema": SRC.APP_SCHEMA, "release_tag": TAG, "version": "9.9.7", "files": [
        {"asset": ARCHIVE, "kind": "git-archive", "name": "ourrepo", "commit": COMMIT, "sha256": sha(ARCHIVE_BYTES), "size": len(ARCHIVE_BYTES),
         "url": "https://github.com/o/ourrepo"}]}).encode())
    r.asset("linux-sources-index-9.9.7.json", json.dumps({"schema": SRC.SCHEMA, "artifacts": [], "packages": []}).encode())
    monkeypatch.setitem(sys.modules, "source_gate", G)
    monkeypatch.setattr(publish, "_releases", lambda repo, tag: [r.doc()])
    monkeypatch.setattr(publish, "_upstream_record", lambda: (None, None))
    return r


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository copy holding only what the acceptance check reads, with a throwaway signer in place of the owner's."""
    root = tmp_path / "repo"
    (root / A.RECORD_DIR).mkdir(parents=True)
    (root / "packaging" / "distribution-gate.json").write_text(json.dumps({"legal_signer_fingerprints": []}))
    (root / A.ALLOWED_SIGNERS).write_text("# none\n")
    monkeypatch.setattr(A, "ROOT", root)
    return root


def signer(tmp_path: Path, root: Path, name: str = "owner-test-key", listed: bool = True) -> tuple[Path, str]:
    key = tmp_path / name
    subprocess.run([KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "throwaway-test-only", "-f", str(key)], check=True)
    fp = subprocess.run([KEYGEN, "-lf", str(key) + ".pub"], capture_output=True, text=True, check=True).stdout.split()[1]
    if listed:
        pub = " ".join(Path(str(key) + ".pub").read_text().split()[:2])
        (root / A.ALLOWED_SIGNERS).write_text(f'redevops-legal-decision namespaces="redevops-legal-decision@v1" {pub}\n')
        (root / A.GATE_FILE).write_text(json.dumps({"legal_signer_fingerprints": [fp]}))
    return key, fp


def write_record(root: Path, doc: dict, key: Path | None, namespace: str = A.NAMESPACE, tag: str = TAG) -> Path:
    p = root / A.RECORD_DIR / f"{tag}.json"
    p.write_text(json.dumps(doc, indent=1) + "\n")
    sig = Path(str(p) + ".sig")
    sig.unlink(missing_ok=True)
    if key is not None:
        subprocess.run([KEYGEN, "-Y", "sign", "-q", "-f", str(key), "-n", namespace, str(p)], check=True, capture_output=True)
    return p


def run_watch(tmp_path, capsys, monkeypatch, denylist: bool = True) -> tuple[int, dict, str]:
    if denylist:
        monkeypatch.setenv("PRIVACY_DENYLIST", TERM + "\n")
    else:
        monkeypatch.delenv("PRIVACY_DENYLIST", raising=False)
    monkeypatch.delenv("PRIVACY_DENYLIST_FILE", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    work = tmp_path / f"work-{len(list(tmp_path.glob('work-*')))}"
    work.mkdir()
    out = work / "watch.json"
    code = publish.watch(argparse.Namespace(repo=REPO, tag=TAG, full_within_hours=48.0, require_denylist=denylist, json=out), work)
    raw = out.read_text()
    return code, json.loads(raw)["releases"][0], capsys.readouterr().out + raw


def proposal(rep: dict, rel: "Release", attested: bool = True) -> dict:
    doc, notes = A.propose({"releases": [rep]}, TAG, "0" * 64, rel.doc())
    for e in doc["assets"]:
        e["denylist_verified_by_owner"] = attested
    return doc


def own_findings(rep: dict, name: str) -> set:
    return {f["rule"] for f in rep["findings"] if f["location"].split("!")[0] == name}


# ------------------------------------------------------------------------------------------------ real member paths, nothing private printed
def test_a_finding_inside_an_archive_names_the_real_member_path_and_line(tmp_path):
    inner = tar({"pkg-1/src/app.py": b"ok\nok\nHOST = '10.9.8.7'\n"})
    outer = tar({"bundle/inner.tar": inner})
    p = tmp_path / "release-sources.tar"
    p.write_bytes(outer)
    s = ps.build_scanner([], ROOT / "LICENSE.md", False, env={}, account="runner", home="/home/runner")
    s.scan_file(p, p.name)
    assert ("net.private-ip", "release-sources.tar!bundle/inner.tar!pkg-1/src/app.py", 3) in s.findings
    assert not any("member-" in w for _, w, _ in s.findings)


def test_the_watch_with_the_denylist_names_no_member_path_no_line_no_term_and_no_value(rel, repo, tmp_path, capsys, monkeypatch):
    code, rep, out = run_watch(tmp_path, capsys, monkeypatch)
    assert code == 1 and rep["acceptance_record"] is None and "ACCEPT" not in out           # no record: the watch is what it was
    hidden = f"{ARCHIVE_L}!{ps.MEMBER_NOT_NAMED}"
    assert f"FINDING net.private-ip  {hidden}  (x1)" in out
    assert f"FINDING secret.github-token  {hidden}  (x1)" in out
    assert f"FINDING pii.email  {hidden}  (x1)" in out                                       # also the member whose path holds the term
    assert "ourrepo-111111111111/" not in out and "fixture.py" not in out
    assert re.search(rf"FINDING identity\.denylist  {re.escape(ARCHIVE_L)}!<denylist location [0-9a-f]{{32}}>  \(x\d+\)", out)
    assert f"FINDING pii.email  {NOTICES_L}!{ps.MEMBER_NOT_NAMED}  (x1)" in out
    assert ARCHIVE not in out and NOTICES not in out                                         # no file is named, only labelled
    low = out.lower()
    for private in (TERM, TOKEN.lower(), "jdoe@zq-corp-mail.dev", "maint@zq-upstream-project.org", "10.1.2.3"):
        assert private not in low, private
    assert not re.search(r"fixture\.py:3\b", out), "the line of the term is never named"
    assert {"name": ARCHIVE_L, "status": "scanned"}.items() <= next(a for a in rep["assets"] if a["name"] == ARCHIVE_L).items()


def test_term_fingerprints_depend_on_the_list_not_on_its_spelling():
    def fp(terms):
        s = ps.Scanner([("identity.denylist", ps.term_rule(t), t) for t in terms])
        return s.location_fingerprint("identity.denylist", "a/b.py", 3)
    assert fp(["Zq Term", "zqother"]) == fp(["zqother", "zq   term"]) != fp(["zqother"])
    assert fp(["zqother"]) != ps.Scanner([("identity.denylist", ps.term_rule("zqother"), "zqother")]).location_fingerprint("identity.denylist", "a/b.py", 4)


def test_the_schemas_are_those_of_the_source_indexes():
    assert (A.LINUX_INDEX_SCHEMA, A.APP_INDEX_SCHEMA) == (SRC.SCHEMA, SRC.APP_SCHEMA)


# ------------------------------------------------------------------------------------------------ the proposal
def test_the_proposal_is_unsigned_exact_and_never_names_an_installer(rel, repo, tmp_path, capsys, monkeypatch):
    rel.asset("App_9.9.7_amd64.deb", b"!<arch>\n")                       # not opened here (too short), and never proposed
    code, rep, _ = run_watch(tmp_path, capsys, monkeypatch)
    with pytest.raises(A.Refused, match="--release"):                    # the report labels files: the release gives the names back
        A.propose({"releases": [rep]}, TAG, "0" * 64)
    doc, notes = A.propose({"releases": [rep]}, TAG, "0" * 64, rel.doc())
    names = {e["name"]: e for e in doc["assets"]}
    assert set(names) == {ARCHIVE, NOTICES}
    assert names[ARCHIVE]["reason"] == {"category": "public-git-archive", "repository": "o/ourrepo", "commit": COMMIT}
    assert names[NOTICES]["reason"] == {"category": "upstream-copyright-texts", "source_index": "linux-sources-index-9.9.7.json"}
    assert all(e["denylist_verified_by_owner"] is False for e in doc["assets"])
    a = names[ARCHIVE]
    assert a["sha256"] == sha(ARCHIVE_BYTES) and a["findings"]["identity.denylist"] == sum(x["count"] for x in a["denylist_locations"]) > 0
    assert A.structure_problems(doc, TAG, proposal=True) == []
    assert any("denylist_verified_by_owner is not true" in p for p in A.structure_problems(doc, TAG))
    assert TERM not in json.dumps(doc)


def test_with_no_record_the_watch_is_unchanged(rel, repo, tmp_path, capsys, monkeypatch):
    code, rep, out = run_watch(tmp_path, capsys, monkeypatch)
    assert code == 1 and rep["acceptance_record"] is None and rep["accepted_assets"] == []
    assert {"net.private-ip", "secret.github-token", "identity.denylist", "pii.email"} <= own_findings(rep, ARCHIVE_L)
    assert "ACCEPTANCE" not in out and "ACCEPTED" not in out


# ------------------------------------------------------------------------------------------------ a valid signed record, and everything that is not
pytestmark_keys = pytest.mark.skipif(KEYGEN is None, reason="ssh-keygen is not on this machine")


@pytestmark_keys
def test_a_valid_signed_record_accepts_exactly_its_assets(rel, repo, tmp_path, capsys, monkeypatch):
    _, rep, _ = run_watch(tmp_path, capsys, monkeypatch)
    key, _ = signer(tmp_path, repo)
    write_record(repo, proposal(rep, rel), key)
    assert A.main(["verify", "--tag", TAG]) == 0
    code, rep2, out = run_watch(tmp_path, capsys, monkeypatch)
    assert code == 0, out
    assert f"ACCEPTED {ARCHIVE_L} sha256 {sha(ARCHIVE_BYTES)}" in out and f"ACCEPTED {NOTICES_L}" in out
    assert rep2["acceptance_record"] == "applied" and rep2["accepted_assets"] == sorted([ARCHIVE_L, NOTICES_L]) and rep2["findings"] == []
    assert "privacy watch: 1 release(s) checked, no finding" in out


@pytestmark_keys
@pytest.mark.parametrize("break_it", ["changed count", "new location", "bad signature", "unsigned", "wrong sha256", "attestation false",
                                      "installer named", "release key", "another tag", "another key", "another namespace", "signature only",
                                      "index named", "host rule", "reason not backed"])
def test_anything_else_fails_loudly_and_sets_nothing_aside(rel, repo, tmp_path, capsys, monkeypatch, break_it):
    _, rep, _ = run_watch(tmp_path, capsys, monkeypatch)
    key, fp = signer(tmp_path, repo)
    doc = proposal(rep, rel)
    a = next(e for e in doc["assets"] if e["name"] == ARCHIVE)
    sign_with = key
    if break_it == "changed count":
        a["findings"]["net.private-ip"] += 1
    elif break_it == "new location":                       # the record lacks one location the scan finds: that one is new
        gone = a["denylist_locations"].pop()
        a["findings"]["identity.denylist"] -= gone["count"]
        if not a["findings"]["identity.denylist"]:
            del a["findings"]["identity.denylist"]
    elif break_it == "wrong sha256":
        a["sha256"] = "f" * 64
    elif break_it == "attestation false":
        a["denylist_verified_by_owner"] = False
    elif break_it == "installer named":
        doc["assets"].append(dict(a, name="App_9.9.7_amd64.deb"))
    elif break_it == "index named":
        doc["assets"].append(dict(a, name="linux-sources-index-9.9.7.json"))
    elif break_it == "host rule":
        a["findings"]["identity.running-account"] = 1
    elif break_it == "reason not backed":
        a["reason"]["commit"] = "2" * 40
    elif break_it == "another tag":
        doc["tag"] = "r0prime-v9.9.6"
    elif break_it == "unsigned":
        sign_with = None
    elif break_it == "another key":
        sign_with, _ = signer(tmp_path, repo, "stranger-key", listed=False)
    elif break_it == "release key":
        monkeypatch.setattr(A._gate(), "RELEASE_KEY_FPR", fp)                       # the throwaway key stands for the release key
    p = write_record(repo, doc, sign_with, namespace="redevops-qa-release@v1" if break_it == "another namespace" else A.NAMESPACE)
    if break_it == "bad signature":
        p.write_text(p.read_text().replace('"net.private-ip": 1', '"net.private-ip": 2'))
    if break_it == "signature only":
        p.unlink()
    code, rep2, out = run_watch(tmp_path, capsys, monkeypatch)
    assert code == 1, break_it
    if break_it in ("changed count", "new location"):    # a valid record: the other asset is still accepted, this one fails as before
        assert rep2["accepted_assets"] == [NOTICES_L] and f"ACCEPTED {ARCHIVE_L}" not in out
    else:
        assert rep2["accepted_assets"] == [] and "ACCEPTED" not in out, "nothing is set aside"
    assert {"net.private-ip", "secret.github-token", "identity.denylist"} <= own_findings(rep2, ARCHIVE_L)
    if break_it not in ("changed count", "new location"):
        assert {"pii.email"} <= own_findings(rep2, NOTICES_L)
    if break_it in ("changed count", "new location"):    # a valid record: the other asset is still accepted, this one fails as before
        assert "ACCEPTANCE DOES NOT MATCH" in out and any(f["rule"] == "acceptance.findings-differ" for f in rep2["findings"])
    else:
        assert "ACCEPTANCE RECORD REFUSED" in out and any(f["rule"] == "acceptance.record-refused" for f in rep2["findings"])
        assert A.main(["verify", "--tag", TAG]) == 1 or break_it in ("installer named", "index named", "reason not backed", "wrong sha256")
    assert TERM not in out.lower()


@pytestmark_keys
def test_changed_findings_fail_even_after_a_valid_record(rel, repo, tmp_path, capsys, monkeypatch):
    """A new finding in the same asset changes its bytes, so the record no longer names it: the asset is scanned and fails."""
    _, rep, _ = run_watch(tmp_path, capsys, monkeypatch)
    key, _ = signer(tmp_path, repo)
    write_record(repo, proposal(rep, rel), key)
    rel.assets[:] = [x for x in rel.assets if x["name"] != NOTICES]
    rel.asset(NOTICES, tar({"usr/share/doc/libzq/copyright": b"Upstream-Contact: <maint@zq-upstream-project.org>\nalso 10.4.4.4\n"}))
    code, rep2, out = run_watch(tmp_path, capsys, monkeypatch)
    assert code == 1 and "GitHub's digest of the asset is not the recorded sha256" in out and rep2["accepted_assets"] == []


@pytestmark_keys
def test_a_signed_legal_record_is_not_an_acceptance(rel, repo, tmp_path, capsys, monkeypatch):
    key, _ = signer(tmp_path, repo)
    p = repo / A.RECORD_DIR / f"{TAG}.json"
    p.write_text("redevops-legal-decision: 1\ndecision: D-LIC-0\noption: a\n\nA decision.\n")
    subprocess.run([KEYGEN, "-Y", "sign", "-q", "-f", str(key), "-n", A.NAMESPACE, str(p)], check=True, capture_output=True)
    record, problems, present = A.load(TAG)
    assert record is None and present and problems == [f"{A.RECORD_DIR}/{TAG}.json is signed but is not JSON"]


def test_the_record_schema_refuses_what_can_never_be_accepted():
    base = {"name": ARCHIVE, "sha256": "a" * 64, "findings": {"pii.email": 1}, "denylist_locations": [],
            "reason": {"category": "public-git-archive", "repository": "o/ourrepo", "commit": COMMIT}, "denylist_verified_by_owner": True}
    doc = {"schema": A.SCHEMA, "tag": TAG, "repository": REPO, "assets": [base]}
    assert A.structure_problems(doc, TAG) == []
    for change, why in (({"name": "App.msi"}, "installer"), ({"name": "x.AppImage"}, "installer"), ({"name": "sources-index.json"}, "JSON"),
                        ({"name": "release-notes.md"}, "notes"), ({"findings": {"identity.home-directory": 1}}, "can never be accepted"),
                        ({"findings": {"unscannable.corrupt-or-unsupported-tar-ReadError": 1}}, "can never be accepted"),
                        ({"findings": {"pii.email": 0}}, "positive"), ({"findings": {"identity.denylist": 2}}, "add up"),
                        ({"denylist_verified_by_owner": "true"}, "not true"), ({"reason": {"category": "other"}}, "reason")):
        probs = A.structure_problems(dict(doc, assets=[dict(base, **change)]), TAG)
        assert any(why in p for p in probs), (change, probs)
    assert A.structure_problems(dict(doc, tag="r0prime-v1"), TAG) == ["the record is for another release tag"]
    assert A.structure_problems(dict(doc, extra=1), TAG)


# ------------------------------------------------------------------------------------------------ the owner's local denylist report
def test_the_denylist_report_is_local_only_and_writes_paths_to_a_private_file(rel, repo, tmp_path, capsys, monkeypatch):
    deny = tmp_path / "deny.txt"
    deny.write_text(f"# private\n{TERM}\n")
    out = tmp_path / "report.tsv"
    monkeypatch.delenv("PRIVACY_DENYLIST", raising=False)
    monkeypatch.delenv("PRIVACY_DENYLIST_FILE", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert publish.main(["denylist-report", "--repo", REPO, "--tag", TAG, "--denylist", str(deny), "--out", str(out)]) == 1
    assert not out.exists()
    monkeypatch.delenv("GITHUB_ACTIONS")
    monkeypatch.delenv("CI", raising=False)
    assert publish.main(["denylist-report", "--repo", REPO, "--tag", TAG, "--denylist", str(deny), "--out", str(out)]) == 0
    printed = capsys.readouterr()
    assert TERM not in (printed.out + printed.err).lower() and "fixture.py" not in printed.out
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    rows = [r.split("\t") for r in out.read_text().splitlines() if not r.startswith("#")][1:]
    assert ["tag", "asset"] == out.read_text().splitlines()[3].split("\t")[:2]
    assert [TAG, ARCHIVE, sha(ARCHIVE_BYTES), "ourrepo-111111111111/tests/fixture.py", "3", "identity.denylist", "1"] in [r[:7] for r in rows]
    # the fingerprints are those the watch prints, so the owner can match each printed location to a path
    _, rep, watched = run_watch(tmp_path, capsys, monkeypatch)
    for r in rows:
        assert f"<denylist location {r[7]}>" in watched
    assert publish.main(["denylist-report", "--repo", REPO, "--tag", TAG, "--denylist", str(deny), "--out", str(out)]) == 1   # never overwritten


def test_a_tag_no_record_can_be_named_for_has_no_record(repo):
    assert A.load("../x") == (None, [], False) and A.load("") == (None, [], False)
    assert A.load(TAG) == (None, [], False)                              # nothing committed: inactive


def test_with_the_denylist_no_location_depends_on_the_list(tmp_path):
    """Whatever the list holds, every finding of every other rule is reported at the same place and count: anyone comparing the public log
    with a run of their own learns nothing about the list (letters across words, a whole name, a name written joined)."""
    note = b"see 10.7.7.7\n"
    members = {"r/aqu/orbit.md": note, "r/docs/Quorb/notes.md": note, "r/docs/QuorbZqmoor.md": note, "r/docs/quorb-zqmoor-x/a.md": note,
               "r/docs/quorb_notes.md": note, "r/src/app.py": b"# by Quorb Zqmoor\nHOST = '10.1.2.3'\n"}
    p = tmp_path / "src.tar"
    p.write_bytes(tar(members))

    def others(listed):
        s = ps.build_scanner([], ROOT / "LICENSE.md", False, env={"PRIVACY_DENYLIST": listed}, account="runner", home="/home/runner")
        s.scan_file(p, p.name)
        return {k: n for k, n in s.findings.items() if k[0] != "identity.denylist"}, s.findings

    unrelated, _ = others("Xylo Vexwrd")
    named, everything = others("Quorb Zqmoor")
    assert any(r == "identity.denylist" for r, _, _ in everything)
    label = "sha256:" + sha(p.read_bytes())[:16]
    assert named == unrelated == {("net.private-ip", f"{label}!{ps.MEMBER_NOT_NAMED}", 0): 6}
    assert not any("quorb" in w.lower() or "orbit" in w or "src.tar" in w for _, w, _ in everything)


def test_without_the_denylist_real_paths_are_named(tmp_path):
    p = tmp_path / "src.tar"
    p.write_bytes(tar({"r/docs/a.md": b"see 10.7.7.7\n"}))
    s = ps.build_scanner([], ROOT / "LICENSE.md", False, env={}, account="runner", home="/home/runner")
    s.scan_file(p, p.name)
    assert ("net.private-ip", "src.tar!r/docs/a.md", 1) in s.findings


def test_asset_labels_depend_on_bytes_or_public_id_never_on_a_name():
    d = "sha256:" + "ab" * 32
    labels = ps.asset_labels([{"name": f"{TERM}-notes.tar", "id": 5, "digest": d}, {"name": "copy.tar", "id": 9, "digest": d},
                              {"name": "old.txt", "id": 3, "digest": None}])
    assert labels == {f"{TERM}-notes.tar": "sha256:" + "ab" * 8, "copy.tar": "sha256:" + "ab" * 8 + "#2", "old.txt": "asset-id:3"}


def test_with_the_denylist_free_text_names_no_file(tmp_path):
    s = ps.build_scanner([], ROOT / "LICENSE.md", False, env={"PRIVACY_DENYLIST": "Quorb Zqmoor"}, account="runner", home="/home/runner")
    s.register_assets({"quorb-sources.tar": "sha256:" + "cd" * 8})
    assert s.public_text("quorb-sources.tar: the downloaded bytes are not the recorded sha256") == \
        "sha256:" + "cd" * 8 + ": the downloaded bytes are not the recorded sha256"
    assert s.asset_label("quorb-sources.tar") == "sha256:" + "cd" * 8


def test_the_proposal_refuses_a_release_whose_digest_differs(rel, repo, tmp_path, capsys, monkeypatch):
    _, rep, _ = run_watch(tmp_path, capsys, monkeypatch)
    other = rel.doc()
    with pytest.raises(A.Refused, match="another release"):
        A.propose({"releases": [rep]}, TAG, "0" * 64, dict(other, tag_name="r0prime-v9.9.6"))
    rep = json.loads(json.dumps(rep))
    next(a for a in rep["assets"] if a["name"] == ARCHIVE_L)["sha256"] = "f" * 64
    with pytest.raises(A.Refused, match="digest"):
        A.propose({"releases": [rep]}, TAG, "0" * 64, other)
