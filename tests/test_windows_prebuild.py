"""The Windows prebuild manifest, the Authenticode digest and the payload comparison: each is tested on synthetic PE files, and every control has a negative control."""
from __future__ import annotations

import hashlib
import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packaging" / "signing"))
import windows_payload_compare as wpc  # noqa: E402
import windows_prebuild_manifest as wpm  # noqa: E402


def make_pe(body: bytes = b"code", overlay: bytes = b"", pe32plus: bool = True) -> bytes:
    """A minimal PE file: DOS header, PE signature, COFF header, optional header with 16 data directories, one section, then an optional overlay."""
    opt_size = 240 if pe32plus else 224
    headers = bytearray(0x200)
    headers[:2] = b"MZ"
    struct.pack_into("<I", headers, 0x3C, 0x80)
    headers[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HHIIIHH", headers, 0x84, 0x8664, 1, 0, 0, 0, opt_size, 0x22)
    opt = 0x98
    struct.pack_into("<H", headers, opt, 0x20B if pe32plus else 0x10B)
    struct.pack_into("<I", headers, opt + 64, 0)                                    # checksum
    sec = opt + opt_size
    headers[sec:sec + 8] = b".text\0\0\0"
    struct.pack_into("<IIII", headers, sec + 8, len(body), 0x1000, 0x200, 0x200)
    return bytes(headers) + body.ljust(0x200, b"\0") + overlay


def sign(pe: bytes, cert: bytes = b"CERTIFICATE-BLOCK" * 20) -> bytes:
    """What a signer does: set the checksum, pad to 8 bytes, append the certificate table and point the data-directory entry at it."""
    data = bytearray(pe)
    checksum, entry, _, _ = wpm.pe_layout(bytes(data))
    struct.pack_into("<I", data, checksum, 0xDEADBEEF)
    while len(data) % 8:
        data.append(0)
    struct.pack_into("<II", data, entry, len(data), len(cert))
    return bytes(data) + cert


@pytest.fixture()
def pe_path(tmp_path):
    def write(name, data):
        p = tmp_path / name
        p.write_bytes(data)
        return p
    return write


def test_a_signature_does_not_change_the_authenticode_digest_and_any_other_change_does(pe_path):
    for pe32plus in (True, False):
        base = make_pe(b"the launcher code", overlay=b"PYINSTALLER-ARCHIVE" * 5, pe32plus=pe32plus)
        unsigned, signed = pe_path("u.exe", base), pe_path("s.exe", sign(base))
        size = len(base)
        assert wpm.sha256_file(unsigned) != wpm.sha256_file(signed)
        assert wpm.authenticode_digest(unsigned) == wpm.authenticode_digest(signed, size) and wpm.has_signature(signed) and not wpm.has_signature(unsigned)
        assert wpm.authenticode_digest(pe_path("a.exe", make_pe(b"the launcher codf", overlay=b"PYINSTALLER-ARCHIVE" * 5, pe32plus=pe32plus))) != wpm.authenticode_digest(unsigned)
        assert wpm.authenticode_digest(pe_path("b.exe", make_pe(b"the launcher code", overlay=b"PYINSTALLER-ARCHIVE" * 5 + b"X", pe32plus=pe32plus))) != wpm.authenticode_digest(unsigned)
        assert wpm.authenticode_digest(pe_path("c.exe", sign(make_pe(b"the launcher code", overlay=b"PYINSTALLER-ARCHIVF" * 5, pe32plus=pe32plus))), size) != wpm.authenticode_digest(unsigned)


@pytest.mark.parametrize("tail", [0, 1, 3, 7, 8, 13])
def test_a_file_that_ends_in_zeros_of_its_own_still_digests_the_same_signed_and_unsigned(pe_path, tail):
    """Found on a Windows runner: the arm64 sidecar is 40172557 bytes, ends in zeros, and signtool padded it by 3. Stripping 'up to 7 trailing zeros' from both sides made the two differ."""
    for body_len in range(0, 8):
        base = make_pe(b"sidecar" + b"x" * body_len, overlay=b"ARCHIVE" * 3 + b"\0" * tail)
        unsigned, signed = pe_path("u.exe", base), pe_path("s.exe", sign(base))
        assert wpm.authenticode_digest(unsigned) == wpm.authenticode_digest(signed, len(base)), (tail, body_len, len(base) % 8)
        payload = {"role": "sidecar", "size": len(base), "authenticode_digest": wpm.authenticode_digest(unsigned), "sha256": wpm.sha256_file(unsigned)}
        assert wpm.match_payload(signed, [payload]) is payload and wpm.match_payload(unsigned, [payload]) is payload


def test_a_signed_file_is_only_digested_with_the_size_of_the_file_it_was_made_from(pe_path):
    base = make_pe(b"launcher", overlay=b"ARCHIVE" * 3)
    signed = pe_path("s.exe", sign(base))
    with pytest.raises(wpm.Refuse, match="size of the unsigned file"):
        wpm.authenticode_digest(signed)
    for wrong in (len(base) - 8, len(base) + 8, 0):
        with pytest.raises(wpm.Refuse, match="padding"):
            wpm.authenticode_digest(signed, wrong)
    for near in (len(base) - 1, len(base) + 1):                      # inside the padding window: not refused, but not the unsigned file's digest either
        try:
            assert wpm.authenticode_digest(signed, near) != wpm.authenticode_digest(pe_path("u.exe", base))
        except wpm.Refuse:
            pass
    padded = bytearray(sign(base))
    cert_off = wpm.pe_layout(bytes(padded))[2]
    if cert_off > len(base):
        padded[len(base)] = 0xFF                                     # a non-zero byte where the signer's padding should be
        assert wpm.match_payload(pe_path("p.exe", bytes(padded)), [{"role": "x", "size": len(base), "authenticode_digest": wpm.authenticode_digest(pe_path("q.exe", base))}]) is None
    assert wpm.match_payload(signed, [{"role": "x", "size": len(base), "authenticode_digest": "0" * 64}]) is None


def test_a_file_that_is_not_a_pe_is_refused(pe_path):
    with pytest.raises(wpm.Refuse):
        wpm.authenticode_digest(pe_path("x.exe", b"MZ" + b"\0" * 100))
    with pytest.raises(wpm.Refuse):
        wpm.authenticode_digest(pe_path("y.exe", b"plain text"))


# ── the manifest ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def world(tmp_path):
    repo = tmp_path / "repo"
    for rel in wpm.LOCKS.values():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(rel + "\n")
    git(repo.parent if False else repo, "init", "-q") if False else subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git(repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "c")
    commit, tree = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
    payloads, installers, state = tmp_path / "payloads", tmp_path / "installers", tmp_path / "state"
    for d in (payloads, installers, state):
        d.mkdir()
    files = {"agentic-r0prime.exe": make_pe(b"launcher"), "redevops-sidecar.exe": make_pe(b"sidecar", overlay=b"ARCHIVE" * 9), "uninstaller-1.exe": make_pe(b"uninstall"),
             "rails-mcp.exe": make_pe(b"helper")}
    requests = []
    for name, data in files.items():
        (payloads / name).write_bytes(data)
        requests.append(f"{wpm.sha256_file(payloads / name)} {name}")
    (tmp_path / "REQUESTS.sha256").write_text("\n".join(requests) + "\n")
    (installers / "Agentic.Apps_0.1.9_x64_en-US.msi").write_bytes(b"msi")
    (installers / "Agentic.Apps_0.1.9_x64-setup.exe").write_bytes(b"nsis")
    (state / "resources").mkdir()
    (state / "resources" / "a.txt").write_text("a")
    ns = type("A", (), {})()
    ns.arch, ns.repo, ns.commit, ns.tree, ns.run_id, ns.run_attempt, ns.workflow_sha = "x64", str(repo), commit, tree, "123", "1", "f" * 40
    ns.installers, ns.payloads, ns.requests, ns.state = str(installers), str(payloads), str(tmp_path / "REQUESTS.sha256"), str(state)
    manifest = wpm.build(ns)
    w = type("W", (), {})()
    w.tmp, w.repo, w.commit, w.tree, w.payloads, w.installers, w.state, w.requests, w.manifest, w.files = tmp_path, repo, commit, tree, payloads, installers, state, tmp_path / "REQUESTS.sha256", manifest, files
    (tmp_path / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))
    w.mpath = tmp_path / "manifest.json"
    return w


def verify_args(w, **kw):
    base = dict(manifest=str(w.mpath), commit=w.commit, tree=w.tree, repo=str(w.repo), payloads=str(w.payloads), requests=str(w.requests), state=str(w.state),
                installers=str(w.installers), record=None, arch="x64", run_id="123")
    base.update(kw)
    return type("V", (), base)()


def test_the_manifest_names_every_signable_payload_with_both_hashes_and_the_pins(world):
    m = world.manifest
    assert m["schema"] == wpm.SCHEMA and {p["role"] for p in m["payloads"]} == {"launcher", "sidecar", "helper", "nsis-uninstaller"}
    assert all(len(p["sha256"]) == 64 and len(p["authenticode_digest"]) == 64 for p in m["payloads"]) and set(m["pins"]) == set(wpm.LOCKS)
    assert m["source"] == {"commit": world.commit, "tree": world.tree} and m["workflow"]["run_id"] == "123" and m["state_tree_sha256"] and m["requests_sha256"]
    assert wpm.verify(verify_args(world)) == []


@pytest.mark.parametrize("name,change", [
    ("a payload replaced", lambda w: (w.payloads / "redevops-sidecar.exe").write_bytes(make_pe(b"other sidecar"))),
    ("a payload removed", lambda w: (w.payloads / "agentic-r0prime.exe").unlink()),
    ("an extra payload", lambda w: (w.payloads / "extra.exe").write_bytes(make_pe(b"x"))),
    ("a payload already signed", lambda w: (w.payloads / "agentic-r0prime.exe").write_bytes(sign(w.files["agentic-r0prime.exe"]))),
    ("the build tree changed", lambda w: (w.state / "resources" / "a.txt").write_text("changed")),
    ("a file added to the build tree", lambda w: (w.state / "resources" / "new.dll").write_text("x")),
    ("an installer replaced", lambda w: (w.installers / "Agentic.Apps_0.1.9_x64-setup.exe").write_bytes(b"other")),
    ("REQUESTS.sha256 changed", lambda w: w.requests.write_text(w.requests.read_text().replace("agentic", "agentiX"))),
])
def test_every_change_to_what_the_prebuild_made_is_refused(world, name, change, capsys):
    change(world)
    assert wpm.verify(verify_args(world)), name


@pytest.mark.parametrize("kw", [dict(commit="1" * 40), dict(tree="2" * 40), dict(arch="arm64"), dict(run_id="999")])
def test_another_commit_tree_architecture_or_run_is_refused(world, kw):
    assert wpm.verify(verify_args(world, **kw))


def test_a_lock_that_changed_after_the_prebuild_is_refused(world):
    (world.repo / "uv.lock").write_text("changed\n")
    subprocess.run(["git", "-C", str(world.repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qam", "later"], check=True)
    m = json.loads(world.mpath.read_text())
    m["pins"]["uv_lock_sha256"] = "0" * 64
    world.mpath.write_text(json.dumps(m))
    assert any("uv_lock_sha256" in p for p in wpm.verify(verify_args(world)))


def test_the_manifest_must_agree_with_the_signed_pre_sign_record(world):
    m = world.manifest
    rec = {"windows_payloads": [{"role": p["role"], "sha256": p["sha256"]} for p in m["payloads"]], "artifacts": {"windows-x64 (msi)": m["installers"]["msi"]["sha256"], "windows-x64 (nsis exe)": m["installers"]["nsis"]["sha256"]},
           "windows_prebuild": {"manifest_sha256": wpm.sha256_file(world.mpath), "run_id": "123"}}
    rp = world.tmp / "rec.json"
    rp.write_text(json.dumps(rec))
    assert wpm.verify(verify_args(world, record=str(rp))) == []
    for mutate in (lambda r: r["windows_payloads"].pop(), lambda r: r["windows_payloads"][0].update(sha256="0" * 64), lambda r: r["artifacts"].update({"windows-x64 (msi)": "0" * 64}),
                   lambda r: r["windows_prebuild"].update(manifest_sha256="0" * 64), lambda r: r["windows_prebuild"].update(run_id="9"), lambda r: r.pop("windows_payloads")):
        bad = json.loads(json.dumps(rec))
        mutate(bad)
        rp.write_text(json.dumps(bad))
        assert wpm.verify(verify_args(world, record=str(rp)))


def test_the_command_line_exits_nonzero_on_a_refusal(world, capsys):
    ok = ["verify", "--manifest", str(world.mpath), "--commit", world.commit, "--tree", world.tree, "--payloads", str(world.payloads), "--requests", str(world.requests)]
    assert wpm.main(ok) == 0
    (world.payloads / "redevops-sidecar.exe").write_bytes(make_pe(b"other"))
    assert wpm.main(ok) == 1 and "REFUSED" in capsys.readouterr().err


# ── the comparison of an installer's content ──────────────────────────────────────────────────────────────────────────────────
@pytest.fixture()
def extracts(world, tmp_path):
    u, s = tmp_path / "u", tmp_path / "s"
    for root in (u, s):
        (root / "app").mkdir(parents=True)
    (u / "app" / "readme.txt").write_text("hello")
    (s / "app" / "readme.txt").write_text("hello")
    (u / "app" / "lib.dll").write_bytes(make_pe(b"a dll that is not signed by us"))
    (s / "app" / "lib.dll").write_bytes(make_pe(b"a dll that is not signed by us"))
    for name in ("agentic-r0prime.exe", "redevops-sidecar.exe", "rails-mcp.exe"):
        (u / "app" / name).write_bytes(world.files[name])
        (s / "app" / name).write_bytes(sign(world.files[name]))
    return u, s


def compare(world, extracts, **kw):
    return wpc.compare(str(extracts[0]), str(extracts[1]), world.manifest, **kw)


def test_the_expected_signature_modifications_are_the_only_ones_accepted(world, extracts):
    r = compare(world, extracts)
    assert r["ok"] and {p["role"] for p in r["payload_pairs"]} == {"launcher", "sidecar", "helper"} and r["problems"] == []


@pytest.mark.parametrize("name,change,text", [
    ("a missing file", lambda u, s: (s / "app" / "readme.txt").unlink(), "missing from the signed installer"),
    ("an unexpected file", lambda u, s: (s / "app" / "extra.txt").write_text("x"), "unexpected in the signed installer"),
    ("a changed data file", lambda u, s: (s / "app" / "readme.txt").write_text("hellO"), "not a signable payload"),
    ("an executable that is not a payload changed", lambda u, s: (s / "app" / "lib.dll").write_bytes(make_pe(b"another dll")), "not a signable payload"),
    ("a payload left unsigned", lambda u, s: (s / "app" / "agentic-r0prime.exe").write_bytes((u / "app" / "agentic-r0prime.exe").read_bytes()), "UNSIGNED"),
    ("a payload changed beyond its signature", lambda u, s: (s / "app" / "redevops-sidecar.exe").write_bytes(sign(make_pe(b"sidecar!", overlay=b"ARCHIVE" * 9))), "beyond its signature"),
    ("a payload with a changed overlay", lambda u, s: (s / "app" / "redevops-sidecar.exe").write_bytes(sign(make_pe(b"sidecar", overlay=b"ARCHIVE" * 9 + b"Z"))), "padding"),
    ("a payload changed and not signed", lambda u, s: (s / "app" / "agentic-r0prime.exe").write_bytes(make_pe(b"launcher!")), "no signature"),
])
def test_every_unexpected_difference_fails_the_comparison(world, extracts, name, change, text):
    change(*extracts)
    r = compare(world, extracts)
    assert not r["ok"] and any(text in p for p in r["problems"]), (name, r["problems"])


def test_the_nsis_uninstaller_is_compared_after_install(world, extracts, tmp_path):
    good = tmp_path / "uninstall.exe"
    good.write_bytes(sign(world.files["uninstaller-1.exe"]))
    assert compare(world, extracts, installed_uninstaller=str(good))["ok"]
    for bad_bytes in (world.files["uninstaller-1.exe"], sign(make_pe(b"another uninstaller"))):
        good.write_bytes(bad_bytes)
        assert not compare(world, extracts, installed_uninstaller=str(good))["ok"]


def test_the_command_line_exit_status(world, extracts, capsys):
    args = ["compare", "--unsigned", str(extracts[0]), "--signed", str(extracts[1]), "--manifest", str(world.mpath)]
    assert wpc.main(args) == 0
    (extracts[1] / "app" / "extra.txt").write_text("x")
    assert wpc.main(args) == 1 and "unexpected in the signed installer" in capsys.readouterr().err


# ── the signed payloads, and the tree after repackaging ───────────────────────────────────────────────────────────────────────
def test_the_signed_payloads_are_the_qualified_ones_signed(world, tmp_path):
    s = tmp_path / "signed"
    s.mkdir()
    for name, data in world.files.items():
        (s / name).write_bytes(sign(data))
    args = ["signed", "--manifest", str(world.mpath), "--signed", str(s)]
    assert wpm.main(args) == 0
    (s / "redevops-sidecar.exe").write_bytes(world.files["redevops-sidecar.exe"])                               # left unsigned
    assert wpm.main(args) == 1
    (s / "redevops-sidecar.exe").write_bytes(sign(make_pe(b"another sidecar")))                                   # signed, but not the qualified one
    assert wpm.main(args) == 1
    (s / "redevops-sidecar.exe").unlink()                                                                          # one missing
    assert wpm.main(args) == 1


def test_repackaging_may_change_only_the_payloads_and_only_by_signing_them(world, tmp_path):
    after = tmp_path / "after"
    shutil.copytree(world.state, after)
    (world.state / "agentic-r0prime.exe.pristine").write_bytes(world.files["agentic-r0prime.exe"])
    shutil.copytree(world.state, tmp_path / "after2")
    args = lambda b, a: ["state-compare", "--manifest", str(world.mpath), "--before", str(b), "--after", str(a)]   # noqa: E731
    assert wpm.main(args(world.state, tmp_path / "after2")) == 0                                                   # nothing changed
    (tmp_path / "after2" / "agentic-r0prime.exe.pristine").write_bytes(sign(world.files["agentic-r0prime.exe"]))
    assert wpm.main(args(world.state, tmp_path / "after2")) == 0                                                   # a payload replaced by its signed self
    (tmp_path / "after2" / "agentic-r0prime.exe.pristine").write_bytes(sign(make_pe(b"rebuilt launcher")))
    assert wpm.main(args(world.state, tmp_path / "after2")) == 1                                                   # an application binary rebuilt
    shutil.copytree(world.state, tmp_path / "after3")
    (tmp_path / "after3" / "resources" / "a.txt").write_text("touched")
    assert wpm.main(args(world.state, tmp_path / "after3")) == 1                                                   # a resource touched
    (tmp_path / "after3" / "resources" / "a.txt").write_text("a")
    (tmp_path / "after3" / "new.dll").write_text("x")
    assert wpm.main(args(world.state, tmp_path / "after3")) == 1                                                   # a new file
    (tmp_path / "after3" / "new.dll").unlink()
    (tmp_path / "after3" / "resources" / "a.txt").unlink()
    assert wpm.main(args(world.state, tmp_path / "after3")) == 1                                                   # a missing file


# ── the post-signing qualification and the link ──────────────────────────────────────────────────────────────────────────────
import argparse  # noqa: E402

import windows_post_sign as wps  # noqa: E402


WEBVIEW2 = {"msi": "a" * 64, "nsis": "b" * 64}
MSI_DUMP = {"tables": {"Property": {"columns": ["Property", "Value"], "rows": [["ProductCode", "{AAA}"], ["ProductName", "Agentic"]]},
                       "CustomAction": {"columns": ["Action", "Type", "Source", "Target"], "rows": [["Wixca", "1", "Binary", "Run"]]},
                       "Component": {"columns": ["Component", "ComponentId"], "rows": [["C1", "{E56F056B-AEDB-58E0-9D3F-30A6023028EE}"]]}},
            "summary": {"2": "Installation Database", "9": "{PKG-1}"}}


def post_fakes(world, verify=None, **over):
    """What wps.run needs on a machine with no Windows Installer and no 7-Zip: the tables, the binary streams and the WebView2 hashes the real tools would read."""
    fakes = dict(verify_fn=verify or (lambda v, files: {"files": [Path(f).name for f in files], "passed": len(files), "ok": True, "exit": 0, "output_tail": ""}),
                 tables_fn=lambda msi: MSI_DUMP, streams_fn=lambda msi: {"Binary.WixUIWixca": "c" * 64}, webview2_fn=lambda msi, nsis: dict(WEBVIEW2))
    fakes.update(over)
    return fakes


@pytest.fixture()
def signed_world(world, tmp_path):
    m = json.loads(world.mpath.read_text())
    m["webview2"] = dict(WEBVIEW2)
    world.mpath.write_text(json.dumps(m, sort_keys=True))
    world.manifest = m
    sdir, sinner, ue, se = tmp_path / "signed", tmp_path / "signed-inner", tmp_path / "ue", tmp_path / "se"
    for d in (sdir, sinner):
        d.mkdir()
    (sdir / "Agentic.Apps_0.1.9_x64_en-US.msi").write_bytes(b"signed msi")
    (sdir / "Agentic.Apps_0.1.9_x64-setup.exe").write_bytes(b"signed nsis")
    for name, data in world.files.items():
        (sinner / name).write_bytes(sign(data))
    for root in (ue, se):
        (root / "app").mkdir(parents=True)
        (root / "app" / "readme.txt").write_text("hello")
    for name in ("agentic-r0prime.exe", "redevops-sidecar.exe", "rails-mcp.exe"):
        (ue / "app" / name).write_bytes(world.files[name])
        (se / "app" / name).write_bytes(sign(world.files[name]))
    ns = argparse.Namespace(arch="x64", manifest=str(world.mpath), unsigned=str(world.installers), signed=str(sdir), signed_payloads=str(sinner), verifier="unused",
                            signing_run_id="777", out=str(tmp_path / "out"), unsigned_extract_msi=str(ue), signed_extract_msi=str(se), unsigned_extract_nsis=str(ue), signed_extract_nsis=str(se))
    ok = lambda verifier, files: {"files": [Path(f).name for f in files], "passed": len(files), "ok": True, "exit": 0, "output_tail": ""}   # noqa: E731
    return ns, ok, world, ue, se, sinner


def test_a_complete_signed_build_is_qualified_and_linked(signed_world):
    ns, ok, world, *_ = signed_world
    r = wps.run(ns, **post_fakes(world, ok))
    assert r["ok"], r["problems"]
    link = json.loads((Path(ns.out) / "signing-link.json").read_text())
    assert link["schema"] == "redevops.windows-signing-link/1" and link["prebuild_manifest_sha256"] == wpm.sha256_file(world.mpath) and link["signing_run_id"] == "777"
    assert {p["role"] for p in link["payloads"]} == {"launcher", "sidecar", "helper", "nsis-uninstaller"} and all(p["unsigned_sha256"] != p["signed_sha256"] for p in link["payloads"])
    assert link["installers"]["msi"]["unsigned_sha256"] == world.manifest["installers"]["msi"]["sha256"] and link["installers"]["msi"]["signed_sha256"] == wpm.sha256_file(Path(ns.signed) / "Agentic.Apps_0.1.9_x64_en-US.msi")
    assert [r["status"] for r in json.loads((Path(ns.out) / "post-sign-results.json").read_text())["results"]] == ["PASS"] * 6


@pytest.mark.parametrize("name,change,text", [
    ("a signature that does not verify", lambda ns, w, ue, se, si: None, "signature verification"),
    ("an unexpected file in the signed installer", lambda ns, w, ue, se, si: (se / "app" / "extra.dll").write_bytes(b"x"), "unexpected in the signed installer"),
    ("a file missing from the signed installer", lambda ns, w, ue, se, si: (se / "app" / "readme.txt").unlink(), "missing from the signed installer"),
    ("an executable changed beyond signing", lambda ns, w, ue, se, si: (se / "app" / "redevops-sidecar.exe").write_bytes(sign(make_pe(b"sidecar", overlay=b"OTHER"))), "padding"),
    ("a signed payload that is not a qualified one", lambda ns, w, ue, se, si: (si / "redevops-sidecar.exe").write_bytes(sign(make_pe(b"foreign"))), "signed payloads"),
    ("a payload left unsigned", lambda ns, w, ue, se, si: (si / "agentic-r0prime.exe").write_bytes(w.files["agentic-r0prime.exe"]), "signed payloads"),
    ("an unsigned installer that is not the manifest's", lambda ns, w, ue, se, si: (Path(ns.unsigned) / "Agentic.Apps_0.1.9_x64-setup.exe").write_bytes(b"swapped"), "not the one the manifest names"),
])
def test_every_failure_of_the_post_sign_qualification_is_refused(signed_world, name, change, text):
    ns, ok, world, ue, se, si = signed_world
    verify = (lambda v, files: {"files": files, "passed": 0, "ok": False, "exit": 1, "output_tail": ""}) if name.startswith("a signature") else ok
    change(ns, world, ue, se, si)
    r = wps.run(ns, **post_fakes(world, verify))
    assert not r["ok"] and any(text in p for p in r["problems"]), (name, r["problems"])
    assert any(row["status"] == "FAIL" for row in json.loads((Path(ns.out) / "post-sign-results.json").read_text())["results"]) or any("not the one" in p for p in r["problems"])


def test_the_post_sign_command_line_fails_on_a_problem_and_the_installer_tools_are_named_when_missing(signed_world, capsys, monkeypatch):
    ns, ok, world, ue, se, si = signed_world
    fk = post_fakes(world, ok)
    monkeypatch.setattr(wps, "verify_signatures", ok)
    monkeypatch.setattr(wps, "msi_tables", fk["tables_fn"])
    monkeypatch.setattr(wps, "msi_streams", fk["streams_fn"])
    monkeypatch.setattr(wps, "webview2", fk["webview2_fn"])
    base = ["--arch", "x64", "--manifest", ns.manifest, "--unsigned", ns.unsigned, "--signed", ns.signed, "--signed-payloads", ns.signed_payloads, "--verifier", "v", "--signing-run-id", "1",
            "--out", ns.out, "--unsigned-extract-msi", str(ue), "--signed-extract-msi", str(se), "--unsigned-extract-nsis", str(ue), "--signed-extract-nsis", str(se)]
    assert wps.main(base) == 0
    (se / "app" / "extra.dll").write_bytes(b"x")
    assert wps.main(base) == 1 and "unexpected in the signed installer" in capsys.readouterr().err
    monkeypatch.setattr(wps.shutil, "which", lambda n: None)
    monkeypatch.setattr(wps.os.path, "exists", lambda p: False)
    with pytest.raises(wpm.Refuse, match="7-Zip"):
        wps.seven_zip()


def test_the_installed_uninstaller_command_accepts_only_the_qualified_one_signed(world, tmp_path, capsys):
    f = tmp_path / "uninstall.exe"
    args = ["check-uninstaller", "--manifest", str(world.mpath), "--installed", str(f)]
    f.write_bytes(sign(world.files["uninstaller-1.exe"]))
    assert wpc.main(args) == 0
    f.write_bytes(world.files["uninstaller-1.exe"])
    assert wpc.main(args) == 1 and "not signed" in capsys.readouterr().err
    f.write_bytes(sign(make_pe(b"another uninstaller")))
    assert wpc.main(args) == 1
    f.write_bytes(b"not an exe")
    assert wpc.main(args) == 1


@pytest.mark.parametrize("arch", ["x64", "arm64"])
@pytest.mark.parametrize("left_out, text", [("rails-mcp.exe", "no helper"), ("redevops-sidecar.exe", "no sidecar"), ("agentic-r0prime.exe", "no launcher")])
def test_review_s1_a_prebuild_without_the_helper_sidecar_or_launcher_is_refused(world, tmp_path, arch, left_out, text, capsys):
    # every Windows build ships rails-mcp.exe (a Tauri externalBin): an x64 manifest without it let the installer carry it unsigned
    payloads = tmp_path / "short-payloads"
    payloads.mkdir()
    requests = []
    for name, data in world.files.items():
        if name != left_out:
            (payloads / name).write_bytes(data)
            requests.append(f"{wpm.sha256_file(payloads / name)} {name}")
    (tmp_path / "SHORT.sha256").write_text("\n".join(requests) + "\n")
    ns = type("A", (), {})()
    ns.arch, ns.repo, ns.commit, ns.tree, ns.run_id, ns.run_attempt, ns.workflow_sha = arch, str(world.repo), world.commit, world.tree, "123", "1", "f" * 40
    ns.installers, ns.payloads, ns.requests, ns.state = str(world.installers), str(payloads), str(tmp_path / "SHORT.sha256"), str(world.state)
    with pytest.raises(wpm.Refuse, match=text):
        wpm.build(ns)
    # and a manifest made without the check (or edited afterwards) fails verify
    m = json.loads(world.mpath.read_text())
    m["arch"] = arch
    m["payloads"] = [p for p in m["payloads"] if p["name"] != left_out]
    edited = tmp_path / "short-manifest.json"
    edited.write_text(json.dumps(m, sort_keys=True))
    problems = wpm.verify(verify_args(world, manifest=str(edited), payloads=None, arch=arch))
    assert any(f"names {text} payload" in p for p in problems), problems


def test_the_names_a_real_build_produces_two_launchers_get_their_own_roles(world, tmp_path):
    """Found on a Windows runner: the MSI build and the NSIS build each make a launcher, so the payloads are two launchers, a sidecar and an uninstaller."""
    payloads = tmp_path / "real-payloads"
    payloads.mkdir()
    requests = []
    for kind, code in (("launcher", b"launcher msi"), ("launcher", b"launcher nsis"), ("sidecar", b"sidecar"), ("helper", b"agent helper"), ("uninstaller", b"uninstall")):
        data = make_pe(code, overlay=b"ARCHIVE" * 4)
        digest = hashlib.sha256(data).hexdigest()
        name = f"{kind}-{digest}.exe"
        (payloads / name).write_bytes(data)
        requests.append(f"{digest}  {name}")
    (tmp_path / "REQ.sha256").write_text("\n".join(requests) + "\n")
    ns = type("A", (), {})()
    ns.arch, ns.repo, ns.commit, ns.tree, ns.run_id, ns.run_attempt, ns.workflow_sha = "x64", str(world.repo), world.commit, world.tree, "9", "1", "f" * 40
    ns.installers, ns.payloads, ns.requests, ns.state = str(world.installers), str(payloads), str(tmp_path / "REQ.sha256"), str(world.state)
    m = wpm.build(ns)
    assert sorted(p["role"] for p in m["payloads"]) == ["helper", "launcher-1", "launcher-2", "nsis-uninstaller", "sidecar"]
    assert len({p["sha256"] for p in m["payloads"]}) == 5
    again = wpm.build(ns)                                  # the same files give the same roles
    assert {p["sha256"]: p["role"] for p in again["payloads"]} == {p["sha256"]: p["role"] for p in m["payloads"]}


@pytest.mark.parametrize("tail", [b"X", b"\0", b"\0" * 7, b"MZ-appended-code" * 4])
def test_bytes_after_the_certificate_table_are_refused_because_no_digest_covers_them(pe_path, tail):
    """Found in the second review: nothing required the table to end at the end of the file, so anything appended after it was ignored by the digest."""
    base = make_pe(b"launcher", overlay=b"ARCHIVE" * 3)
    payload = {"role": "x", "size": len(base), "authenticode_digest": wpm.authenticode_digest(pe_path("q.exe", base)), "sha256": "0" * 64}
    good = pe_path("good.exe", sign(base))
    assert wpm.authenticode_digest(good, len(base)) == payload["authenticode_digest"] and wpm.match_payload(good, [payload]) is payload
    bad = pe_path("bad.exe", sign(base) + tail)
    with pytest.raises(wpm.Refuse, match="does not end at the end of the file"):
        wpm.authenticode_digest(bad, len(base))
    assert wpm.match_payload(bad, [payload]) is None
