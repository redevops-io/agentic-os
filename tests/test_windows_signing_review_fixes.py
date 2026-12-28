"""The findings of the independent review of the Windows signing prebuild (PR #1000), each with a test that fails without its fix."""
from __future__ import annotations

import argparse
import json
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging" / "signing"))

import windows_arm64_store_track as wat  # noqa: E402
import windows_msi_tables as wmt  # noqa: E402
import windows_payload_compare as wpc  # noqa: E402
import windows_post_sign as wps  # noqa: E402
import windows_prebuild_manifest as wpm  # noqa: E402
from test_windows_prebuild import MSI_DUMP, WEBVIEW2, make_pe, post_fakes, sign, signed_world, world  # noqa: E402,F401  (fixtures)


# ── B2: the verifier is called with --require-timestamp and both EKUs ────────────────────────────────────────────────────────────

STUB = """#!/usr/bin/env python3
import sys
args = sys.argv[1:]
files = [a for a in args if a.endswith(('.exe', '.msi'))]
need_ts = '--require-timestamp' in args
ekus = [args[i + 1] for i, a in enumerate(args) if a == '--expect-eku']
cn = args[args.index('--expect-cn') + 1] if '--expect-cn' in args else None
bad = 0
for f in files:
    data = open(f, 'rb').read()
    ok = cn == 'ReDevOps.io LLC' and '1.3.6.1.5.5.7.3.3' in ekus and '1.3.6.1.4.1.311.97.1.0' in ekus
    if b'NO-TIMESTAMP' in data and need_ts:
        ok = False
    print(f'checks: {{}} => ' + ('PASS' if ok else 'FAIL'))
    bad += 0 if ok else 1
sys.exit(1 if bad else 0)
"""


def stub(tmp_path):
    p = tmp_path / "stub_verifier.py"
    p.write_text(STUB)
    return str(p)


def test_the_verifier_gets_a_required_timestamp_both_ekus_and_the_exact_signer(tmp_path):
    good = tmp_path / "good.exe"
    good.write_bytes(b"signed and timestamped")
    r = wpm.verify_signatures(stub(tmp_path), [str(good)])
    assert r["ok"] and r["passed"] == 1
    assert "--require-timestamp" in r["args"] and r["args"].count("--expect-eku") == 2 and "1.3.6.1.4.1.311.97.1.0" in r["args"] and "ReDevOps.io LLC" in r["args"]


def test_a_file_with_no_timestamp_fails_the_signature_row(tmp_path):
    """The verifier defaults to countersignature_mode=permit: without --require-timestamp an untimestamped file passes. The stub fails it only when the flag is passed."""
    bad = tmp_path / "untimestamped.exe"
    bad.write_bytes(b"signed NO-TIMESTAMP")
    r = wpm.verify_signatures(stub(tmp_path), [str(bad)])
    assert not r["ok"] and r["exit"] == 1
    assert wps.verify_signatures(stub(tmp_path), [str(bad)])["ok"] is False                          # the post-sign module calls the same function


def test_the_post_sign_module_has_no_verifier_arguments_of_its_own():
    text = (Path(wps.__file__)).read_text()
    assert "--expect-eku" not in text and "--require-timestamp" not in text and "EXPECT_EKU" not in text


# ── S1: the payload inside each installer is the file sign-inner signed ───────────────────────────────────────────────────────

def test_a_payload_signed_by_another_signing_is_refused_even_with_the_right_digest(signed_world):
    ns, ok, world, ue, se, si = signed_world
    (se / "app" / "redevops-sidecar.exe").write_bytes(sign(world.files["redevops-sidecar.exe"], cert=b"ANOTHER-SIGNATURE" * 20))        # same content, another signature
    r = wps.run(ns, **post_fakes(world, ok))
    assert not r["ok"] and any("is not the file that was signed" in p for p in r["problems"]), r["problems"]


def test_a_signed_payload_that_is_in_neither_installer_is_refused(signed_world):
    ns, ok, world, ue, se, si = signed_world
    for root in (ue, se):
        (root / "app" / "agentic-r0prime.exe").unlink()
    r = wps.run(ns, **post_fakes(world, ok))
    assert not r["ok"] and any("is in neither installer" in p for p in r["problems"]), r["problems"]


def test_the_link_records_the_hash_of_the_payload_found_inside_the_installers(signed_world):
    ns, ok, world, *_ = signed_world
    r = wps.run(ns, **post_fakes(world, ok))
    emb = r["link"]["checks"]["embedded_payloads"]
    assert set(emb) == {"launcher", "sidecar", "helper"} and all(len(v["signed_sha256"]) == 64 for v in emb.values())


# ── S7: the MSI tables, binary streams and summary ───────────────────────────────────────────────────────────────────────────

def rid(c):
    return "I" + c * 32


def dump(**changes):
    """A small MSI whose File, Component and Directory ids are the random ones the bundler writes, with a graph that can be re-pointed: two directories, two components, two files, a custom action that names a directory."""
    d = json.loads(json.dumps(MSI_DUMP))
    d["tables"]["File"] = {"columns": ["File", "Component_", "FileName", "FileSize", "Sequence"],
                           "rows": [["Path", "C1", "agentic.exe", "1000", "1"], ["Bin_redevops_sidecar.exe", "C1", "redevops-sidecar.exe", "2000", "4"],
                                    ["PathFile_I" + rid("a")[1:], rid("b"), "k4d_fpm.md|NOTICES.md", "10", "2"], ["PathFile_I" + rid("e")[1:], rid("f"), "7-dqdpu8.md|LICENSING.md", "20", "3"]]}
    d["tables"]["Component"] = {"columns": ["Component", "ComponentId", "Directory_", "Attributes", "Condition", "KeyPath"],
                                "rows": [["C1", "{E56F056B-AEDB-58E0-9D3F-30A6023028EE}", "INSTALLDIR", "0", "", "Path"], [rid("b"), "{A1B2C3D4-0001-4000-8000-000000000001}", rid("c"), "0", "", "PathFile_" + rid("a")], [rid("f"), "{A1B2C3D4-0002-4000-8000-000000000002}", rid("d"), "0", "", "PathFile_" + rid("e")]]}
    d["tables"]["Directory"] = {"columns": ["Directory", "Directory_Parent", "DefaultDir"], "rows": [[rid("c"), "INSTALLDIR", "xyz123|Licenses"], [rid("d"), "INSTALLDIR", "qrs456|Resources"]]}
    d["tables"]["FeatureComponents"] = {"columns": ["Feature_", "Component_"], "rows": [["App", "C1"], ["App", rid("b")], ["App", rid("f")]]}
    d["tables"]["CustomAction"]["rows"].append(["SetLicDir", "51", rid("c"), "[Licenses]"])
    d["tables"]["MsiFileHash"] = {"columns": ["File_", "Options", "HashPart1"], "rows": [["Path", "0", "111"]]}
    for k, fn in changes.items():
        fn(d)
    return d


def another_build(d):
    """What the next build of the same sources writes: every random id new, new component GUIDs, another cabinet order, other 8.3 short names."""
    text = json.dumps(d)
    for old, new in (("a", "1"), ("b", "2"), ("c", "3"), ("e", "4"), ("f", "5"), ("d", "6")):
        text = text.replace("I" + old * 32, "I" + new * 32)
    text = text.replace("A1B2C3D4-0001-4000-8000-000000000001", "C9D8E7F6-1111-4222-9333-444444444441").replace("A1B2C3D4-0002-4000-8000-000000000002", "C9D8E7F6-2222-4222-9333-444444444442").replace("k4d_fpm", "m0n9b8").replace("xyz123", "uvw789")
    d.clear()
    d.update(json.loads(text))
    rows = d["tables"]["File"]["rows"]
    seq = [r[4] for r in rows]
    for r, q in zip(rows, reversed(seq)):
        r[4] = q


MANIFEST = {"payloads": [{"size": 1000, "role": "launcher"}]}


def test_tables_that_differ_only_in_what_a_build_and_a_signing_change_are_accepted():
    signed = dump(a=lambda d: d["tables"]["Property"]["rows"].__setitem__(0, ["ProductCode", "{BBB}"]),
                  b=lambda d: d["summary"].update({"9": "{PKG-2}"}),
                  n=another_build,
                  c=lambda d: d["tables"]["File"]["rows"].__setitem__(0, ["Path", "C1", "agentic.exe", "1500", d["tables"]["File"]["rows"][0][4]]),
                  e=lambda d: d["tables"]["MsiFileHash"]["rows"].__setitem__(0, ["Path", "0", "999"]))
    r = wmt.compare(dump(), signed, MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})
    assert r["ok"], r["problems"]
    assert r["payload_file_rows"] == 1


def repoint(table, row, col, to):
    def change(d):
        d["tables"][table]["rows"][row][d["tables"][table]["columns"].index(col)] = to
    return change


@pytest.mark.parametrize("name,change,text", [
    ("a custom action target", lambda d: d["tables"]["CustomAction"]["rows"].__setitem__(0, ["Wixca", "1", "Binary", "Evil"]), "table CustomAction"),
    ("a new custom action", lambda d: d["tables"]["CustomAction"]["rows"].append(["Evil", "3138", "x", "cmd"]), "table CustomAction"),
    ("a property", lambda d: d["tables"]["Property"]["rows"].__setitem__(1, ["ProductName", "Other"]), "table Property"),
    ("a table that is new", lambda d: d["tables"].update({"Registry": {"columns": ["Registry"], "rows": [["r"]]}}), "not in the qualified MSI"),
    ("a table that is gone", lambda d: d["tables"].pop("CustomAction"), "missing from the signed MSI"),
    ("a file size that is not a payload's", lambda d: d["tables"]["File"]["rows"].__setitem__(2, ["PathFile_" + rid("a"), rid("b"), "k4d_fpm.md|NOTICES.md", "20", "2"]), "table File"),
    ("a payload that got smaller", lambda d: d["tables"]["File"]["rows"].__setitem__(0, ["Path", "C1", "agentic.exe", "900", "1"]), "table File"),
    ("a file that is new", lambda d: d["tables"]["File"]["rows"].append(["PathFile_" + rid("9"), "C1", "evil.dll", "5", "4"]), "table File"),
    ("a file in another component directory", lambda d: d["tables"]["Component"]["rows"].__setitem__(0, ["C1", "{E56F056B-AEDB-58E0-9D3F-30A6023028EE}", "SYSTEMFOLDER", "0", "", "Path"]), "table Component"),
    ("a file hash row added", lambda d: d["tables"]["MsiFileHash"]["rows"].append(["x", "0", "5"]), "table MsiFileHash"),
    ("the summary template", lambda d: d["summary"].update({"2": "Another"}), "summary property 2"),
    # the graph: a re-pointed reference to ANOTHER random id of the same kind is not hidden by the ids being random
    ("a custom action re-pointed to another directory", repoint("CustomAction", 1, "Source", rid("d")), "table CustomAction"),
    ("a component re-pointed to another directory", repoint("Component", 1, "Directory_", rid("d")), "table Component"),
    ("a file re-pointed to another component", repoint("File", 2, "Component_", rid("f")), "table File"),
    ("a component's key path re-pointed to another file", repoint("Component", 1, "KeyPath", "PathFile_" + rid("e")), "table Component"),
    ("a directory re-parented", repoint("Directory", 0, "Directory_Parent", rid("d")), "table Directory"),
    ("a feature that names another component", repoint("FeatureComponents", 1, "Component_", rid("f")), "table FeatureComponents"),
    ("the cabinet sequence numbers changed to other numbers", repoint("File", 2, "Sequence", "9"), "sequence numbers"),
])
def test_every_change_to_what_the_msi_does_is_refused(name, change, text):
    r = wmt.compare(dump(), dump(n=another_build, x=change), MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})
    assert not r["ok"] and any(text in p for p in r["problems"]), (name, r["problems"])


def test_two_builds_with_the_ids_swapped_between_two_equal_looking_files_are_told_apart():
    """The labels come from the graph, not from a blank: the licence file in the Licenses directory and the one in Resources are different even though both ids are random."""
    base = dump()
    swapped = dump(n=another_build)
    rows = swapped["tables"]["Component"]["rows"]
    rows[1][2], rows[2][2] = rows[2][2], rows[1][2]                       # each component now sits in the other's directory
    r = wmt.compare(base, swapped, MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})
    assert not r["ok"] and any("table Component" in p for p in r["problems"])


def test_a_changed_binary_stream_or_one_that_is_added_or_removed_is_refused():
    base = {"Binary.WixUIWixca": "1" * 64, "Binary.MicrosoftEdgeWebView2RuntimeInstaller.exe": "2" * 64}
    assert wmt.compare(dump(), dump(), MANIFEST, base, dict(base))["ok"]
    for signed in ({**base, "Binary.WixUIWixca": "3" * 64}, {**base, "Binary.New": "4" * 64}, {"Binary.WixUIWixca": "1" * 64}):
        r = wmt.compare(dump(), dump(), MANIFEST, base, signed)
        assert not r["ok"] and any("binary stream" in p for p in r["problems"])
    assert not wmt.compare(dump(), dump(), MANIFEST, {}, {})["ok"]                                    # nothing compared is not a pass


def test_the_powershell_shapes_a_one_row_or_one_column_table_comes_back_in_are_read():
    flat = {"tables": {"Upgrade": {"columns": "UpgradeCode", "rows": ["x"]}, "Empty": {"columns": ["A", "B"], "rows": None}, "One": {"columns": ["A", "B"], "rows": ["1", "2"]},
                        "Component": {"columns": ["Component", "ComponentId"], "rows": ["C", "{E56F056B-AEDB-58E0-9D3F-30A6023028EE}"]}}, "summary": {}}
    r = wmt.compare(flat, flat, MANIFEST, {"s": "1" * 64}, {"s": "1" * 64})
    assert r["ok"] and r["tables_compared"] == 4, r["problems"]


def test_the_post_sign_results_fail_on_a_changed_custom_action(signed_world):
    ns, ok, world, *_ = signed_world
    changed = json.loads(json.dumps(MSI_DUMP))
    changed["tables"]["CustomAction"]["rows"][0][3] = "Evil"
    calls = []

    def tables(msi):
        calls.append(msi)
        return MSI_DUMP if len(calls) == 1 else changed          # the qualified MSI first, then the signed one
    r = wps.run(ns, **post_fakes(world, ok, tables_fn=tables))
    rows = {x["name"]: x["status"] for x in json.loads((Path(ns.out) / "post-sign-results.json").read_text())["results"]}
    assert not r["ok"] and rows[wpm.POST_SIGN_ROWS[4]] == "FAIL" and all(v == "PASS" for k, v in rows.items() if k != wpm.POST_SIGN_ROWS[4])


# ── S10: the WebView2 offline installer the bundler downloads ────────────────────────────────────────────────────────────────

def test_the_webview2_installer_inside_the_signed_installers_must_be_the_recorded_one(signed_world):
    ns, ok, world, *_ = signed_world
    r = wps.run(ns, **post_fakes(world, ok, webview2_fn=lambda msi, nsis: {"msi": "d" * 64, "nsis": WEBVIEW2["nsis"]}))
    assert not r["ok"] and any(p.startswith("webview2:") for p in r["problems"])
    manifest = json.loads(Path(ns.manifest).read_text())
    manifest.pop("webview2")
    Path(ns.manifest).write_text(json.dumps(manifest))
    r = wps.run(ns, **post_fakes(world, ok))
    assert not r["ok"] and any("records no WebView2" in p for p in r["problems"])


def test_the_manifest_records_the_webview2_hashes_from_the_installers(world, tmp_path):
    seven = tmp_path / "7z"
    seven.write_text("""#!/usr/bin/env python3
import sys, os, hashlib
args = sys.argv[1:]
out = [a for a in args if a.startswith('-o')][0][2:]
src = args[-1]
os.makedirs(out + '/x', exist_ok=True)
open(out + '/x/MicrosoftEdgeWebView2RuntimeInstaller.exe', 'wb').write(b'webview2 of ' + os.path.basename(src).encode())
""")
    seven.chmod(seven.stat().st_mode | stat.S_IXUSR)
    got = wpm.webview2_hashes(str(seven), str(world.installers / "Agentic.Apps_0.1.9_x64_en-US.msi"), str(world.installers / "Agentic.Apps_0.1.9_x64-setup.exe"))
    assert set(got) == {"msi", "nsis"} and got["msi"] != got["nsis"]
    broken = tmp_path / "7z-none"
    broken.write_text("#!/bin/sh\nexit 0\n")
    broken.chmod(broken.stat().st_mode | stat.S_IXUSR)
    with pytest.raises(wpm.Refuse, match="expected one WebView2"):
        wpm.webview2_hashes(str(broken), str(world.installers / "Agentic.Apps_0.1.9_x64_en-US.msi"), str(world.installers / "Agentic.Apps_0.1.9_x64-setup.exe"))


def test_the_arm64_manifest_records_its_vcpkg_ref_and_openssl_version(world):
    m = dict(world.manifest, arch="arm64")
    path = world.tmp / "arm.json"
    path.write_text(json.dumps(m))
    args = argparse.Namespace(manifest=str(path), arch="arm64", commit=None, tree=None, repo=None, run_id=None, payloads=None, requests=None, state=None, installers=None, record=None, seven_zip=None)
    assert any("vcpkg" in p for p in wpm.verify(args))
    m["toolchain_pins"] = {"vcpkg_ref": "a" * 40, "vcpkg_openssl": "openssl:arm64-windows-static-md 3.4.1"}
    path.write_text(json.dumps(m))
    assert not [p for p in wpm.verify(args) if "vcpkg" in p]
    m["toolchain_pins"]["vcpkg_openssl"] = "unrecorded"
    path.write_text(json.dumps(m))
    assert any("vcpkg" in p for p in wpm.verify(args))


# ── S6: the installed uninstaller ────────────────────────────────────────────────────────────────────────────────────────────

def test_the_installed_uninstaller_must_be_the_file_that_was_signed_and_its_signature_must_verify(world, tmp_path, capsys):
    signed_dir = tmp_path / "signed-inner"
    signed_dir.mkdir()
    qualified = sign(world.files["uninstaller-1.exe"])
    (signed_dir / "uninstaller-1.exe").write_bytes(qualified)
    installed = tmp_path / "installed" / "uninstall.exe"
    installed.parent.mkdir()
    out = tmp_path / "result.json"
    args = ["check-uninstaller", "--manifest", str(world.mpath), "--installed", str(installed), "--signed-payloads", str(signed_dir), "--verifier", stub(tmp_path), "--out", str(out)]
    installed.write_bytes(qualified)
    assert wpc.main(args) == 0
    res = json.loads(out.read_text())
    assert res["results"][0]["status"] == "PASS" and res["installed_sha256"] == wpm.sha256_file(installed) and res["signature_verified"] and res["compared_with_signed_payloads"]
    installed.write_bytes(sign(world.files["uninstaller-1.exe"], cert=b"ANOTHER-SIGNATURE" * 20))             # right content, another signature: not the file that was signed
    assert wpc.main(args) == 1 and "not the file sign-inner signed" in capsys.readouterr().err
    assert json.loads(out.read_text())["results"][0]["status"] == "FAIL"
    installed.write_bytes(sign(world.files["uninstaller-1.exe"], cert=b"NO-TIMESTAMP" * 20))
    (signed_dir / "uninstaller-1.exe").write_bytes(sign(world.files["uninstaller-1.exe"], cert=b"NO-TIMESTAMP" * 20))   # the same bytes, but the signature does not verify
    assert wpc.main(args) == 1 and "do not verify" in capsys.readouterr().err
    assert wpc.main(["check-uninstaller", "--manifest", str(world.mpath), "--installed", str(installed)]) == 0     # the old form (digest and a certificate table) still works, but is no longer the workflow's


# ── S2: the arm64 Store-track assembler ──────────────────────────────────────────────────────────────────────────────────────

def store_inputs(tmp_path, rows):
    post = tmp_path / "post.json"
    post.write_text(json.dumps({"arch": "arm64", "results": rows, "problems": []}))
    pay = tmp_path / "pay"
    pay.mkdir(exist_ok=True)
    smoke = tmp_path / "smoke.json"
    smoke.write_text(json.dumps({"summary": {"pass": 3, "fail": 0}}))
    return ["--post-sign", str(post), "--payloads-dir", str(pay), "--msi-platform", "Arm64;1033", "--smoke-msi", str(smoke), "--smoke-nsis", str(smoke), "--out", str(tmp_path / "o.json")]


def arm_payload(tmp_path):
    data = bytearray(make_pe(b"arm"))
    data[0x84:0x86] = (0xAA64).to_bytes(2, "little")
    (tmp_path / "pay").mkdir(exist_ok=True)
    (tmp_path / "pay" / "launcher.exe").write_bytes(bytes(data))


def test_the_store_track_needs_every_post_sign_row_and_none_missing(tmp_path, capsys):
    arm_payload(tmp_path)
    full = [{"name": n, "status": "PASS"} for n in wpm.POST_SIGN_ROWS]
    assert wat.main(store_inputs(tmp_path, full)) == 0
    for rows in ([], full[:3], [r for r in full if "Authenticode" not in r["name"]], full + [{"name": "an extra row", "status": "PASS"}], full[:-1] + [dict(full[-1], status="FAIL")]):
        assert wat.main(store_inputs(tmp_path, rows)) == 1, rows
        capsys.readouterr()


def make_msi(path, template: str, pad_to: int = 0):
    """A minimal compound file (MS-CFB v3, 512-byte sectors) holding only a summary information stream whose Template (PID 7) is `template`.
    Below 4096 bytes the stream lives in the mini stream (as in a real MSI); pad_to >= 4096 puts it in regular sectors."""
    import struct
    t = template.encode("latin-1") + b"\0"
    t += b"\0" * (-len(t) % 4)
    props = [(1, struct.pack("<IhH", 2, 1252, 0)), (7, struct.pack("<II", 0x1E, len(template) + 1) + t)]
    body, offs = b"", []
    for pid, val in props:
        offs.append((pid, 8 + 8 * len(props) + len(body)))
        body += val
    section = struct.pack("<II", 8 + 8 * len(props) + len(body), len(props)) + b"".join(struct.pack("<II", p, o) for p, o in offs) + body
    stream = struct.pack("<HHI", 0xFFFE, 0, 0x00020006) + b"\0" * 16 + struct.pack("<I", 1) + bytes(range(16)) + struct.pack("<I", 0x30) + section
    stream = stream.ljust(pad_to, b"\0")
    END, FREE, FATSECT = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD
    sec = lambda b: b.ljust(-(-len(b) // 512) * 512 or 512, b"\0")  # noqa: E731

    def dirent(name, typ, start, size):
        n = name.encode("utf-16-le") + b"\0\0"
        e = bytearray(128)
        e[:len(n)] = n
        struct.pack_into("<H", e, 0x40, len(n))
        e[0x42] = typ
        struct.pack_into("<III", e, 0x44, FREE, FREE, 1 if typ == 5 else FREE)
        struct.pack_into("<II", e, 0x74, start, size)
        return bytes(e)

    mini = len(stream) < 4096
    if mini:
        nmini = -(-len(stream) // 64)
        container = stream.ljust(nmini * 64, b"\0")
        ncont = -(-len(container) // 512)
        fat = [FATSECT, END, END] + [4 + i for i in range(ncont - 1)] + [END]
        minifat = [i + 1 for i in range(nmini - 1)] + [END]
        dirs = dirent("Root Entry", 5, 3, len(container)) + dirent("\x05SummaryInformation", 2, 0, len(stream))
        sectors = [None, sec(dirs), sec(b"".join(struct.pack("<I", x) for x in minifat + [FREE] * (128 - len(minifat)))), sec(container)]
        minifat_start, nminifat = 2, 1
    else:
        n = -(-len(stream) // 512)
        fat = [FATSECT, END] + [3 + i for i in range(n - 1)] + [END]
        dirs = dirent("Root Entry", 5, END, 0) + dirent("\x05SummaryInformation", 2, 2, len(stream))
        sectors = [None, sec(dirs), sec(stream)]
        minifat_start, nminifat = END, 0
    sectors[0] = b"".join(struct.pack("<I", x) for x in fat + [FREE] * (128 - len(fat)))
    hdr = bytearray(512)
    hdr[:8] = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
    struct.pack_into("<HHHHH", hdr, 0x18, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIIIII", hdr, 0x28, 0, 1, 1, 0, 4096, minifat_start, nminifat, END, 0)
    for i in range(109):
        struct.pack_into("<I", hdr, 0x4C + 4 * i, 0 if i == 0 else FREE)
    Path(path).write_bytes(bytes(hdr) + b"".join(sectors))


@pytest.mark.parametrize("pad_to", [0, 4096])
def test_the_msi_template_is_read_from_the_compound_file_itself(tmp_path, pad_to):
    for template in ("Arm64;1033", "x64;0", "Intel;1033"):
        make_msi(tmp_path / "a.msi", template, pad_to)
        assert wat.msi_template(tmp_path / "a.msi") == template
    (tmp_path / "not.msi").write_bytes(b"MZ" + b"\0" * 600)
    with pytest.raises(wpm.Refuse):
        wat.msi_template(tmp_path / "not.msi")


def arm64_prebuild(tmp_path, template="Arm64;1033", machine=0xAA64):
    import hashlib
    inst, pay = tmp_path / "inst", tmp_path / "pay-unsigned"
    inst.mkdir(exist_ok=True)
    pay.mkdir(exist_ok=True)
    make_msi(inst / "A_arm64.msi", template)
    (inst / "A_arm64-setup.exe").write_bytes(b"nsis")
    payloads = []
    for role, name in (("launcher-1", "launcher-1.exe"), ("sidecar", "sidecar.exe"), ("helper", "helper.exe"), ("nsis-uninstaller", "uninstaller.exe")):
        data = bytearray(make_pe(role.encode()))
        data[0x84:0x86] = (0x14C if role == "nsis-uninstaller" else machine).to_bytes(2, "little")         # the NSIS uninstaller stub is x86
        (pay / name).write_bytes(bytes(data))
        payloads.append({"role": role, "name": name, "sha256": hashlib.sha256(bytes(data)).hexdigest()})
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()  # noqa: E731
    man = tmp_path / "manifest.json"
    man.write_text(json.dumps({"arch": "arm64", "installers": {"msi": {"name": "A_arm64.msi", "sha256": sha(inst / "A_arm64.msi")},
                                                               "nsis": {"name": "A_arm64-setup.exe", "sha256": sha(inst / "A_arm64-setup.exe")}}, "payloads": payloads}))
    return ["presign", "--manifest", str(man), "--installers", str(inst), "--payloads", str(pay), "--out", str(tmp_path / "checks.json")]


def test_the_arm64_pre_sign_checks_run_on_the_unsigned_prebuild_and_fail_on_the_wrong_platform_or_machine(tmp_path, capsys):
    import presign_record as pr
    assert wat.main(arm64_prebuild(tmp_path)) == 0
    out = json.loads((tmp_path / "checks.json").read_text())
    assert [r["check"] for r in out["results"]] == list(pr.ARM64_PRESIGN) and all(r["status"] == "pass" for r in out["results"])
    assert out["msi_template"] == "Arm64;1033" and out["pe_machines"] == {"helper": "0xaa64", "launcher-1": "0xaa64", "sidecar": "0xaa64"}
    assert wat.main(arm64_prebuild(tmp_path, template="x64;1033")) == 1
    assert wat.main(arm64_prebuild(tmp_path, machine=0x8664)) == 1
    # the agent helper ships in every build: an arm64 prebuild without it does not pass
    args = arm64_prebuild(tmp_path)
    man = json.loads(Path(args[2]).read_text())
    man["payloads"] = [p for p in man["payloads"] if p["role"] != "helper"]
    Path(args[2]).write_text(json.dumps(man))
    assert wat.main(args) == 1 and json.loads((tmp_path / "checks.json").read_text())["pe_machines"] == {"launcher-1": "0xaa64", "sidecar": "0xaa64"}
    args = arm64_prebuild(tmp_path)
    (tmp_path / "pay-unsigned" / "sidecar.exe").write_bytes(b"another file")
    assert wat.main(args) == 2                                                                                  # not the manifest's bytes: refused, no result
    args = arm64_prebuild(tmp_path)
    (tmp_path / "inst" / "A_arm64-setup.exe").write_bytes(b"another installer")
    assert wat.main(args) == 2
    capsys.readouterr()


def test_the_post_sign_rows_the_release_gate_requires_are_the_rows_the_job_writes():
    gate = next(g for g in json.loads((Path(wps.__file__).resolve().parents[2] / "packaging" / "acceptance" / "required_gates.json").read_text())["manual_gates"] if g["id"] == "windows-signed-qualification")
    assert tuple(gate["required"]) == wpm.POST_SIGN_ROWS and gate["min_pass"] == len(wpm.POST_SIGN_ROWS)


# ── B4: the repackaged containers are checked before anything is signed ──────────────────────────────────────────────────────

import hashlib  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402

import windows_container_check as wcc  # noqa: E402

FAKE_7Z = """#!/usr/bin/env python3
import json, os, shutil, sys
args = sys.argv[1:]
out = [a for a in args if a.startswith('-o')][0][2:]
archive = args[-1]
plan = json.load(open(os.environ['FAKE_7Z_PLAN']))
src = plan[os.path.basename(archive)] if os.path.basename(archive) in plan else plan[archive]
os.makedirs(out, exist_ok=True)
for root, _, files in os.walk(src):
    for f in files:
        rel = os.path.relpath(os.path.join(root, f), src)
        os.makedirs(os.path.dirname(os.path.join(out, rel)) or out, exist_ok=True)
        shutil.copyfile(os.path.join(root, f), os.path.join(out, rel))
"""


class Containers:
    """A qualified unsigned MSI and NSIS and the repackaged ones, as the fake 7-Zip 'extracts' them."""

    def __init__(self, world, tmp):
        self.world, self.tmp = world, Path(tmp)
        self.signed_inner = self.tmp / "signed-inner"
        self.signed_inner.mkdir()
        for name, data in world.files.items():
            (self.signed_inner / name).write_bytes(sign(data))
        self.unsigned = self.tmp / "unsigned"
        self.unsigned.mkdir()
        self.repack = self.tmp / "repack"
        self.repack.mkdir()
        self.msi_u, self.msi_r, self.nsis_u, self.nsis_r = (self.tmp / n for n in ("msi-u", "msi-r", "nsis-u", "nsis-r"))
        self.cab_u, self.cab_r = self.tmp / "cab-u", self.tmp / "cab-r"
        for d in (self.msi_u, self.msi_r, self.nsis_u, self.nsis_r, self.cab_u, self.cab_r):
            d.mkdir()
        wv_m, wv_n = b"webview2 for the msi", b"webview2 for the nsis"
        for root, cab, sign_it, suffix in ((self.msi_u, self.cab_u, False, "u"), (self.msi_r, self.cab_r, True, "r")):
            (root / "Binary.WixUIWixca").write_bytes(b"custom action dll")
            (root / "Binary.MicrosoftEdgeWebView2RuntimeInstaller.exe").write_bytes(wv_m)
            (root / "!Property").write_bytes(b"table")
            (root / "app.cab").write_bytes(b"cab " + suffix.encode())
            # the members of the cabinet are named by the File keys of the MSI, and the keys of the resources are random at every build: the unsigned MSI's are a and e, the repackaged one's 1 and 4
            ids = ("a", "e") if suffix == "u" else ("1", "4")
            (cab / ("PathFile_I" + ids[0] * 32)).write_bytes(b"resource A")
            (cab / ("PathFile_I" + ids[1] * 32)).write_bytes(b"resource B")
            for key, name in (("Path", "agentic-r0prime.exe"), ("Bin_redevops_sidecar.exe", "redevops-sidecar.exe")):
                (cab / key).write_bytes(sign(world.files[name]) if sign_it else world.files[name])
        for root, sign_it in ((self.nsis_u, False), (self.nsis_r, True)):
            (root / "$TEMP").mkdir()
            (root / "$TEMP" / "MicrosoftEdgeWebView2RuntimeInstaller.exe").write_bytes(wv_n)
            (root / "Licenses").mkdir()
            (root / "Licenses" / "LICENSE").write_text("licence")
            for name in ("agentic-r0prime.exe", "redevops-sidecar.exe"):
                (root / name).write_bytes(sign(world.files[name]) if sign_it else world.files[name])
        # the manifest as the prebuild made it (installers are the files in world.installers: copy them here, the fake 7-Zip is told what is inside)
        self.msi_name, self.nsis_name = "Agentic.Apps_0.1.9_x64_en-US.msi", "Agentic.Apps_0.1.9_x64-setup.exe"
        shutil.copy(world.installers / self.msi_name, self.unsigned / self.msi_name)
        shutil.copy(world.installers / self.nsis_name, self.unsigned / self.nsis_name)
        (self.repack / self.msi_name).write_bytes(b"repackaged msi")
        (self.repack / self.nsis_name).write_bytes(b"repackaged nsis")
        m = json.loads(world.mpath.read_text())
        m["webview2"] = {"msi": hashlib.sha256(wv_m).hexdigest(), "nsis": hashlib.sha256(wv_n).hexdigest()}
        self.mpath = self.tmp / "m.json"
        self.mpath.write_text(json.dumps(m))
        self.seven = self.tmp / "7zz"
        self.seven.write_text(FAKE_7Z)
        self.seven.chmod(self.seven.stat().st_mode | stat.S_IXUSR)
        self.plan = self.tmp / "plan.json"
        self.write_plan()

    def write_plan(self):
        self.plan.write_text(json.dumps({str(self.unsigned / self.msi_name): str(self.msi_u), str(self.repack / self.msi_name): str(self.msi_r),
                                         str(self.unsigned / self.nsis_name): str(self.nsis_u), str(self.repack / self.nsis_name): str(self.nsis_r)}))
        os.environ["FAKE_7Z_PLAN"] = str(self.plan)

    def cab_plan(self):
        # the cabinet inside each fake MSI is extracted to its own folder: the fake 7-Zip is keyed by the cab's path in the temporary folder, so give it by file name
        plan = json.loads(self.plan.read_text())
        plan["app.cab"] = None
        return plan

    def args(self):
        return argparse.Namespace(manifest=str(self.mpath), unsigned_installers=str(self.unsigned), containers=str(self.repack), signed_payloads=str(self.signed_inner),
                                  seven_zip=str(self.seven), out=str(self.tmp / "result.json"))


@pytest.fixture()
def containers(world, tmp_path, monkeypatch):
    c = Containers(world, tmp_path)
    original = wcc.extract

    def fake_extract(seven, archive, dest):
        """app.cab of the unsigned MSI is the unsigned cab folder, that of the repackaged one the repackaged folder (the cab file's bytes say which)."""
        data = Path(archive).read_bytes() if os.path.isfile(archive) else b""
        if archive.endswith(".cab"):
            src = c.cab_u if data == b"cab u" else c.cab_r
            shutil.copytree(src, dest)
            return
        original(seven, archive, dest)
    monkeypatch.setattr(wcc, "extract", fake_extract)
    return c


def test_containers_with_every_payload_replaced_by_its_signed_file_pass(containers):
    r = wcc.run(containers.args())
    assert r["ok"], r["problems"]
    assert r["msi_cabinet_files"] == 4 and r["nsis_files_compared"] >= 4


@pytest.mark.parametrize("name,change,text", [
    ("an msi payload that is not the signed file", lambda c: (c.cab_r / "Bin_redevops_sidecar.exe").write_bytes(sign(c.world.files["redevops-sidecar.exe"], cert=b"OTHER" * 20)), "not in the qualified one"),
    ("an msi payload left unsigned", lambda c: (c.cab_r / "Path").write_bytes(c.world.files["agentic-r0prime.exe"]), "not in the qualified one"),
    ("an extra file in the msi cabinet", lambda c: (c.cab_r / "evil.dll").write_bytes(b"evil"), "not in the qualified one"),
    ("a file missing from the msi cabinet", lambda c: (c.cab_r / ("PathFile_I" + "1" * 32)).unlink(), "missing from the repackaged one"),
    ("a changed custom action dll", lambda c: (c.msi_r / "Binary.WixUIWixca").write_bytes(b"evil dll"), "MSI stream Binary.WixUIWixca"),
    ("a new binary stream", lambda c: (c.msi_r / "Binary.New").write_bytes(b"x"), "MSI stream Binary.New"),
    ("a changed webview2 installer in the msi", lambda c: (c.msi_r / "Binary.MicrosoftEdgeWebView2RuntimeInstaller.exe").write_bytes(b"another webview2"), "webview2"),
    ("a changed webview2 installer in the nsis", lambda c: (c.nsis_r / "$TEMP" / "MicrosoftEdgeWebView2RuntimeInstaller.exe").write_bytes(b"another webview2"), "webview2"),
    ("an nsis payload that is not the signed file", lambda c: (c.nsis_r / "redevops-sidecar.exe").write_bytes(sign(c.world.files["redevops-sidecar.exe"], cert=b"OTHER" * 20)), "not the file that was signed"),
    ("an nsis payload left unsigned", lambda c: (c.nsis_r / "agentic-r0prime.exe").write_bytes(c.world.files["agentic-r0prime.exe"]), "UNSIGNED"),
    ("an extra file in the nsis setup", lambda c: (c.nsis_r / "evil.exe").write_bytes(b"evil"), "unexpected in the signed installer"),
    ("a changed licence in the nsis setup", lambda c: (c.nsis_r / "Licenses" / "LICENSE").write_text("another"), "not a signable payload"),
    ("a signed payload that is not a qualified one", lambda c: (c.signed_inner / "redevops-sidecar.exe").write_bytes(sign(make_pe(b"foreign"))), "not one of the qualified payloads"),
    ("an unsigned installer that is not the manifest's", lambda c: (c.unsigned / c.nsis_name).write_bytes(b"swapped"), "not the one the manifest names"),
])
def test_every_way_the_repackaged_containers_can_differ_is_refused_before_signing(containers, name, change, text):
    change(containers)
    r = wcc.run(containers.args())
    assert not r["ok"] and any(text in p for p in r["problems"]), (name, r["problems"])


def test_the_command_exits_one_and_writes_the_result(containers, capsys):
    argv = ["--manifest", str(containers.mpath), "--unsigned-installers", str(containers.unsigned), "--containers", str(containers.repack), "--signed-payloads", str(containers.signed_inner),
            "--seven-zip", str(containers.seven), "--out", str(containers.tmp / "r.json")]
    assert wcc.main(argv) == 0
    (containers.cab_r / "evil.dll").write_bytes(b"evil")
    assert wcc.main(argv) == 1 and "CONTAINER CHECK" in capsys.readouterr().err
    assert json.loads((containers.tmp / "r.json").read_text())["ok"] is False


# ── what a credentialed job runs, and in what order ──────────────────────────────────────────────────────────────────────────

import re  # noqa: E402
import struct  # noqa: E402

from test_windows_signing_workflows import ARCHS, job_text, load, text  # noqa: E402,F401

SIGNING = {"x64": "windows-signing-r0prime.yml", "arm64": "windows-signing-r0prime-arm64.yml"}
PREBUILD = {"x64": "windows-prebuild-r0prime.yml", "arm64": "windows-prebuild-r0prime-arm64.yml"}
FETCH = re.compile(r"\bcurl\b|\bwget\b|\bpip3? install|python3? -m pip|\bnpm\b|\bbrew\b|apt(-get)?\s+install|\bcargo install|\btar\s+-?x|\bunzip\b|download-artifact|actions/checkout"
                   r"|urllib|\brequests\b|http\.client|httpx|aiohttp|socket\.create_connection|\bgit\s+(fetch|clone|pull|submodule|ls-remote|remote)\b|\bgh\s|\bgh$|\buv\s|\buvx\b|\bnpx\b|\bgo (get|install)\b"
                   r"|Invoke-WebRequest|Invoke-RestMethod|\biwr\b|\birm\b|Start-BitsTransfer|Net\.WebClient|DownloadFile|DownloadString|\b7zz?\b|\b7za\b|msiextract|msiexec|Expand-Archive|\bnc\s|\bscp\b|\bsftp\b|\brsync\b|\bbash\s+-[a-z]*c\b|\bsh\s+-[a-z]*c\b|\beval\b|\bsource\s|(^|[;&|]\s*)\.\s+\S|\bopenssl\b|\bssh\b|python3?\s+(-\S+\s+)*-c\s+.*(socket|ssl|\bsys\.modules\b|__import__|importlib)|\bsocket\b|\bssl\b")


def steps_of(name, job):
    return load(name)["jobs"][job]["steps"]


def login_index(steps):
    hits = [i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("azure/login@")]
    assert len(hits) == 1
    return hits[0]


def run_of(step):
    return step.get("run", "")


@pytest.mark.parametrize("arch", SIGNING)
@pytest.mark.parametrize("job", ["sign-inner", "sign-container"])
def test_nothing_is_downloaded_installed_or_unpacked_after_the_azure_login(arch, job):
    """Review finding 3: the JDK, the jar and the Python packages were fetched after azure/login, with id-token: write in the job. Everything now comes first and by hash."""
    steps = steps_of(SIGNING[arch], job)
    after = steps[login_index(steps) + 1:]
    for s in after:
        body = run_of(s) + str(s.get("uses", ""))
        assert not FETCH.search(body), (arch, job, s.get("name"), FETCH.search(body).group(0))


@pytest.mark.parametrize("arch", SIGNING)
@pytest.mark.parametrize("job", ["sign-inner", "sign-container"])
def test_every_download_in_a_credentialed_job_is_checked_against_a_pinned_sha256_before_it_is_used(arch, job):
    steps = steps_of(SIGNING[arch], job)
    for s in steps[:login_index(steps)]:
        body = run_of(s)
        if re.search(r"\bcurl\b", body):
            pins = re.findall(r'WANT="([0-9a-f]{64})"', body)
            assert len(pins) == 1, (job, s.get("name"))
            assert re.search(r'GOT="\$\(shasum -a 256 [^)]*\)"', body) and re.search(r'"\$GOT" ?(=|!=) ?"\$WANT"', body)
            use = re.search(r"\btar -x|\bunzip\b", body)
            if use:
                assert body.index("$WANT") < use.start(), "the hash is checked before the archive is unpacked"
        if re.search(r"pip3? install|-m pip install", body):
            assert "--require-hashes" in body and "--only-binary=:all:" in body and "--no-deps" in body and "signing-venv.lock" in body


@pytest.mark.parametrize("arch", SIGNING)
def test_the_signing_venv_lock_names_signify_0_9_3_and_olefile_with_a_hash_for_every_wheel(arch):
    lock = (Path(wps.__file__).resolve().parent / "signing-venv.lock").read_text()
    reqs = re.findall(r"(?m)^([A-Za-z0-9_.-]+)==(\S+) \\$", lock)
    names = {n.lower().replace("_", "-"): v for n, v in reqs}
    assert names["signify"] == "0.9.3" and names["olefile"] == "0.47" and "certvalidator" in names and "oscrypto" in names
    blocks = re.split(r"(?m)^(?=[A-Za-z0-9_.-]+==)", lock)[1:]
    assert len(blocks) == len(names) and all(len(re.findall(r"--hash=sha256:[0-9a-f]{64}", b)) >= 1 for b in blocks)
    for fn in list(SIGNING.values()) + list(PREBUILD.values()):
        for m in re.finditer(r"signify==([0-9.]+)", text(fn)):
            raise AssertionError(f"{fn} installs signify=={m.group(1)} by itself: only the lock may")


@pytest.mark.parametrize("arch", SIGNING)
def test_the_post_sign_job_uses_the_locked_verifier_venv_and_never_a_bare_pip_install(arch):
    name = SIGNING[arch]
    body = job_text(name, "verify-signed")
    assert "--require-hashes" in body and "signing-venv.lock" in body and "check_venv_matches_lock.py" in body
    assert "venv-v/Scripts/python -I dispatch/packaging/signing/windows_post_sign.py" in body
    for fn in (name, PREBUILD[arch]):
        for step in load(fn)["jobs"].values():
            for s in step["steps"]:
                for line in run_of(s).splitlines():
                    if re.search(r"pip3? install|-m pip install", line):
                        assert "--require-hashes" in line, (fn, line)
    assert "pefile" not in text(PREBUILD[arch])


@pytest.mark.parametrize("arch", SIGNING)
def test_the_containers_are_decided_by_a_credential_free_job_that_sign_container_depends_on(arch):
    """Review B4 residual: the MSI tables need Windows, so the content check cannot run in the macOS job that holds the Azure token. A verify job decides, sign-container only re-hashes."""
    doc = load(SIGNING[arch])
    jobs = doc["jobs"]
    assert list(jobs)[:6] == ["guard", "verify-inputs", "sign-inner", "repackage", "verify-containers", "sign-container"]
    assert jobs["verify-containers"]["needs"] == "repackage" and jobs["sign-container"]["needs"] == ["verify-inputs", "verify-containers"]   # D5: the signing mode comes from verify-inputs
    assert jobs["verify-signed"]["needs"] == "sign-container"
    assert jobs["verify-containers"]["runs-on"] == ("windows-2022" if arch == "x64" else "windows-11-arm")
    vc = job_text(SIGNING[arch], "verify-containers")
    assert "windows_container_verify.py" in vc and "--seven-zip" in vc and "approved-containers.json" in vc and "name: approved-containers" in vc and "name: container-verify" in vc
    assert "--containers round2-dl" in vc and "--signed-payloads signed-inner-dl" in vc and "--unsigned-installers unsigned-dl" in vc
    assert "run-id: ${{ github.event.inputs.prebuild_run_id }}" in vc
    sc = steps_of(SIGNING[arch], "sign-container")
    check = [i for i, s in enumerate(sc) if "check_approved_containers.py" in run_of(s)]
    assert len(check) == 2 and check[0] < login_index(sc) and check[1] < login_index(sc)                  # fail-fast, and again on the exact files handed to the signer
    assert "--containers round2-dl" in run_of(sc[check[0]]) and '--containers "$RUNNER_TEMP/container-inputs"' in run_of(sc[check[1]])
    assert any(s.get("with", {}).get("name") == "approved-containers" for s in sc if str(s.get("uses", "")).startswith("actions/download-artifact"))
    assert not any(s.get("with", {}).get("name") in ("unsigned-installers", "signed-inner") for s in sc if str(s.get("uses", "")).startswith("actions/download-artifact"))


@pytest.mark.parametrize("arch", SIGNING)
@pytest.mark.parametrize("job", ["sign-inner", "sign-container"])
def test_a_credentialed_job_opens_no_archive_it_did_not_pin_and_parses_no_installer(arch, job):
    """The 7-Zip run on attacker-influenced archives was inside the job that holds the token. Now the only extraction is of the sha256-pinned JDK tarball."""
    body = job_text(SIGNING[arch], job)
    code = re.sub(r"(?m)^\s*#.*$", "", body)
    for forbidden in ("7zz", "7z ", "7z.exe", "msiextract", "msiexec", "unzip", "zipfile", "Expand-Archive", "windows_container_check", "windows_msi_tables", "msi_tables_dump", "windows_payload_compare", "windows_prebuild_manifest.py signed", "cabextract"):
        assert forbidden not in code, (arch, job, forbidden)
    for line in code.splitlines():
        if re.search(r"\btar\s+-?x", line):
            assert "jdk.tar.gz" in line, (arch, job, line)


@pytest.mark.parametrize("arch", SIGNING)
def test_the_verify_job_has_no_credential_surface(arch):
    body = job_text(SIGNING[arch], "verify-containers")
    code = re.sub(r"(?m)^\s*#.*$", "", body)
    for forbidden in ("azure", "id-token", "environment:", "secrets.", "vars.", "windows-signing", "jsign", "signtool", "az ", "persist-credentials: true"):
        assert forbidden not in code, (arch, forbidden)
    job = load(SIGNING[arch])["jobs"]["verify-containers"]
    assert job["permissions"] == {"contents": "read", "actions": "read"} and "environment" not in job
    for s in job["steps"]:
        if str(s.get("uses", "")).startswith("actions/checkout@"):
            assert s["with"]["persist-credentials"] is False


@pytest.mark.parametrize("snippet", [
    "curl -fsSL https://example.invalid/x", "wget https://example.invalid/x", "pip install x", "python -m pip install x", "npm install x", "brew install x", "apt-get install x", "cargo install x", "tar -xzf x.tgz",
    "unzip x.zip", "python3 -c 'import urllib.request; urllib.request.urlopen(1)'", "python3 -c 'import requests'", "python3 -c 'import http.client'", "git fetch origin", "git clone https://x", "git pull", "git submodule update",
    "gh run download 1", "gh api x", "uv pip install x", "uv run x", "Invoke-WebRequest https://x", "iwr https://x", "Start-BitsTransfer -Source x", "(New-Object Net.WebClient).DownloadFile('x','y')", "7zz x a.zip", "7z x a.zip",
    "msiextract a.msi", "msiexec /a a.msi", "Expand-Archive a.zip", "nc example.invalid 1", "scp a b:", "rsync a b:",
    "bash -c 'curl x'", "bash -lc 'echo hi'", "sh -c 'echo hi'", "eval \"$CMD\"", "source ./tool.sh", ". ./tool.sh", "true && . ./tool.sh", "openssl s_client -connect x:443", "ssh host ls",
    "python3 -c 'import socket; socket.create_connection((\"x\", 1))'", "python3 -I -c 'import ssl'", "python3 -c '__import__(\"urllib.request\")'"])
def test_every_way_of_fetching_or_unpacking_after_the_login_is_recognised(snippet):
    """Review: the post-login test knew only curl, wget, pip, npm, brew, cargo install, tar, unzip and download-artifact."""
    assert FETCH.search(snippet), snippet


@pytest.mark.parametrize("snippet", [
    "./packaging/signing/sign_windows_r0prime_v3.sh --stage inner --real", "az role assignment list --query x", "cat \"$OUT/EVIDENCE.txt\" || true", "shasum -a 256 file", "set -euo pipefail",
    "\"$RUNNER_TEMP/venv-v/bin/python\" -I -c 'import signify'"])
def test_the_post_login_pattern_does_not_flag_what_the_signing_stage_legitimately_runs(snippet):
    assert not FETCH.search(snippet), snippet


@pytest.mark.parametrize("arch", SIGNING)
def test_no_workflow_expression_of_a_dispatch_input_is_pasted_into_a_shell_command(arch):
    """Review S5: the run id came from github.event.inputs inside a run: block. A person's input reaches a shell only through env."""
    for fn in (SIGNING[arch], PREBUILD[arch]):
        for jname, job in load(fn)["jobs"].items():
            for s in job["steps"]:
                assert not re.search(r"\$\{\{\s*(github\.event\.inputs|inputs)\.", run_of(s)), (fn, jname, s.get("name"))
    assert "PREBUILD_RUN_ID: ${{ github.event.inputs.prebuild_run_id }}" in job_text(SIGNING[arch], "repackage")


@pytest.mark.parametrize("arch", SIGNING)
def test_repackage_fails_on_a_compile_line_and_checks_the_record(arch):
    body = job_text(SIGNING[arch], "repackage")
    assert body.count("tee \"$RUNNER_TEMP/bundle-") == 2 and "check_no_compile.py" in body
    verify = body[body.index("The build tree is exactly the manifest's"):body.index("Download signed-inner files")]
    assert f"--record dispatch/packaging/signing/presign/{ARCHS[arch][2]}" in verify


def test_a_bundling_log_with_a_compile_download_or_index_line_fails_and_a_quiet_one_passes(tmp_path):
    import check_no_compile as cnc
    quiet = tmp_path / "quiet.log"
    quiet.write_text("       Debug [tauri_cli] found project\n    Bundling Agentic.msi\n    Finished 1 bundle at: x.msi\n")
    assert cnc.main([str(quiet)]) == 0
    for line in ("\x1b[1m\x1b[92m   Compiling\x1b[0m proc-macro2 v1.0.107", "   Compiling agentic v0.1.0", "     Running `rustc --crate-name x`", "  Downloaded serde v1.0.1", "    Updating crates.io index"):
        bad = tmp_path / "bad.log"
        bad.write_text("Bundling\n" + line + "\n")
        assert cnc.main([str(bad)]) == 1, line
    empty = tmp_path / "empty.log"
    empty.write_text("")
    assert cnc.main([str(empty)]) == 1                                        # a log that is empty checked nothing
    assert cnc.main([]) == 2


def test_a_venv_with_another_version_or_an_extra_package_does_not_match_its_lock(tmp_path, monkeypatch):
    import check_venv_matches_lock as cvl
    lock = tmp_path / "x.lock"
    lock.write_text("alpha==1.0 \\\n    --hash=sha256:" + "a" * 64 + "\nbeta==2.0 \\\n    --hash=sha256:" + "b" * 64 + "\n")

    class D:
        def __init__(self, n, v):
            self.metadata, self.version = {"Name": n}, v
    have = [D("alpha", "1.0"), D("Beta", "2.0"), D("pip", "99")]
    monkeypatch.setattr(cvl.metadata, "distributions", lambda: have)
    assert cvl.problems(str(lock)) == []
    have[1] = D("beta", "2.1")
    assert any("locked 2.0, installed 2.1" in p for p in cvl.problems(str(lock)))
    have[1] = D("beta", "2.0")
    have.append(D("evil", "1"))
    assert any("not in the lock" in p for p in cvl.problems(str(lock)))


@pytest.mark.parametrize("arch", SIGNING)
def test_the_signing_workflow_is_dispatch_only_checks_ancestry_and_never_keeps_the_token(arch):
    name = SIGNING[arch]
    doc = load(name)
    trig = doc.get(True, doc.get("on"))
    assert set(trig) == {"workflow_dispatch"}
    assert "git merge-base --is-ancestor \"$BUILD_COMMIT\" HEAD" in job_text(name, "guard")
    for jname, job in doc["jobs"].items():
        for s in job["steps"]:
            if str(s.get("uses", "")).startswith("actions/checkout@"):
                assert (s.get("with") or {}).get("persist-credentials") is False, (jname, s)


@pytest.mark.parametrize("arch", SIGNING)
def test_the_installed_uninstaller_is_found_through_the_products_own_entry_and_verified(arch):
    name = SIGNING[arch]
    job = "verify-installed" if arch == "x64" else "install-smoke"
    body = job_text(name, job)
    assert "find_installed_uninstaller.ps1" in body and "check-uninstaller" in body and "--signed-payloads signed-inner-dl" in body and "--verifier" in body
    assert "-Recurse -Filter 'uninstall.exe'" not in body and "-Filter 'uninstall.exe'" not in body              # a search of Program Files finds another product's uninstaller (7-Zip)
    ps1 = (Path(wps.__file__).resolve().parent / "find_installed_uninstaller.ps1").read_text()
    assert "Uninstall" in ps1 and "redevops-sidecar.exe" in ps1 and "$found.Count -ne 1" in ps1
    if arch == "x64":
        assert "--out post-sign-installed/uninstaller-result.json" in body and "post-sign-installed/tested.json" in body and "name: post-sign-installed" in body
        gate = next(g for g in json.loads((Path(wps.__file__).resolve().parents[2] / "packaging" / "acceptance" / "required_gates.json").read_text())["manual_gates"] if g["id"] == "windows-signed-uninstaller")
        assert gate["dir"] == "windows-post-sign-installed" and gate["file"] == "uninstaller-result.json" and gate["variant"] == "windows-x64 (nsis exe)"


@pytest.mark.parametrize("arch", PREBUILD)
def test_the_prebuild_records_what_the_bundler_downloads_and_what_the_arm64_build_links(arch):
    t = text(PREBUILD[arch])
    assert t.count('--seven-zip "$SEVEN"') == 2                                       # in the manifest build and in its verification
    if arch == "arm64":
        assert '--extra-pin "vcpkg_ref=$VCPKG_REF"' in t and '--extra-pin "vcpkg_openssl=$VCPKG_OPENSSL"' in t and "vcpkg.exe\" list openssl" in t
    else:
        assert "vcpkg" not in t


def test_the_release_publication_binds_the_post_sign_results_by_hash_and_does_not_claim_a_manifest_check_it_does_not_run():
    brief = (Path(wps.__file__).resolve().parent / "WINDOWS-SIGNING-REVIEW-BRIEF.md").read_text()
    publish = text("release-publish.yml")
    assert "windows-link-check" in publish and "--results post-sign/post-sign-results.json" in publish
    if "manifest-check" not in publish:
        assert "manifest-check is run by whoever assembles the final manifest" in brief


# ── found on a Windows runner (the signing trial) ────────────────────────────────────────────────────────────────────────────

def test_the_short_names_the_bundler_makes_up_at_every_build_do_not_make_two_msis_differ():
    """'2y4d_fpm.md|NOTICES_MISSING.md' against '1_wcjikc.txt|THIRD_PARTY_NOTICES.txt': the 8.3 part is new at every build, the long name is the file."""
    base = dump()
    other = dump(n=another_build)                                                  # also changes k4d_fpm and xyz123, the 8.3 parts
    assert wmt.compare(base, other, MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})["ok"]
    other["tables"]["File"]["rows"][2][2] = "m0n9b8.md|NOTICE.md"                  # another LONG name is another file
    r = wmt.compare(base, other, MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})
    assert not r["ok"] and any("table File" in p for p in r["problems"])
    other = dump(n=another_build)
    other["tables"]["Directory"]["rows"][0][2] = "uvw789|Elsewhere"
    assert any("table Directory" in p for p in wmt.compare(base, other, MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})["problems"])


def test_the_cabinet_is_not_compared_as_a_blob_and_the_package_copy_msiexec_writes_is_dropped(tmp_path, monkeypatch):
    seven = tmp_path / "7z"
    seven.write_text("#!/usr/bin/env python3\nimport sys, os\nout=[a for a in sys.argv if a.startswith('-o')][0][2:]\nos.makedirs(out, exist_ok=True)\n"
                     "open(out + '/app.cab', 'wb').write(b'cab')\nopen(out + '/Binary.WixUIWixca', 'wb').write(b'dll')\nopen(out + '/!Property', 'wb').write(b'table')\nopen(out + '/[5]SummaryInformation', 'wb').write(b'x')\n")
    seven.chmod(seven.stat().st_mode | stat.S_IXUSR)
    got = wmt.streams(str(seven), str(tmp_path / "x.msi"))
    assert list(got) == ["Binary.WixUIWixca"]
    root = tmp_path / "extract"
    (root / "PFiles").mkdir(parents=True)
    (root / "Agentic Apps_0.1.9_x64_en-US.msi").write_bytes(b"the package copy")
    (root / "PFiles" / "keep.msi").write_bytes(b"a payload that happens to end in .msi")
    wps.drop_admin_copy(str(root))
    assert not (root / "Agentic Apps_0.1.9_x64_en-US.msi").exists() and (root / "PFiles" / "keep.msi").exists()


def test_no_powershell_string_has_a_variable_followed_by_a_colon():
    """Found on a Windows runner: "... beside $un: ..." is a parse error (a drive-qualified variable name). The PowerShell here cannot be run on a developer machine, so the pattern is looked for."""
    bad = re.compile(r'"[^"\n]*\$(?!env:|global:|script:|local:|private:)[A-Za-z_][A-Za-z0-9_]*:[^"\n]*"')
    texts = {p.name: p.read_text() for p in Path(wps.__file__).resolve().parent.glob("*.ps1")}
    for fn in list(SIGNING.values()) + list(PREBUILD.values()):
        for jname, job in load(fn)["jobs"].items():
            for s in job["steps"]:
                if s.get("shell") == "pwsh":
                    texts[f"{fn}:{jname}:{s.get('name')}"] = s.get("run", "")
    assert len(texts) >= 4
    for name, body in texts.items():
        assert not bad.search(body), (name, bad.search(body).group(0))


# ── the verify job's decision and the signing job's re-hash ────────────────────────────────────────────────────────────────────

import windows_container_verify as wcv  # noqa: E402
import check_approved_containers as cac  # noqa: E402


def verify_args(c, out_dir):
    return argparse.Namespace(manifest=str(c.mpath), unsigned_installers=str(c.unsigned), containers=str(c.repack), signed_payloads=str(c.signed_inner), seven_zip=str(c.seven), arch="x64",
                              prebuild_run_id="123", run_id="777", run_attempt="1", workflow_sha="f" * 40, out=str(out_dir / "approved-containers.json"), result=str(out_dir / "container-verify.json"))


def members_of(folder):
    return {p.name: p.read_bytes() for p in Path(folder).iterdir() if p.is_file()}


def hash_rows(members):
    return {"columns": ["File_", "Options", "HashPart1", "HashPart2", "HashPart3", "HashPart4"], "rows": [[k, "0", *wmt.md5_parts(hashlib.md5(v).digest())] for k, v in sorted(members.items())]}


def verify_with(c, repackaged_change, tmp_path, unsigned_change=None):
    """The qualified MSI's dump and the repackaged one's, each with the MsiFileHash rows the bundler would write for the members of ITS cabinet (so a clean repackage is clean)."""
    base = dump(h=lambda d: d["tables"].update({"MsiFileHash": hash_rows(members_of(c.cab_u))}), **({"u": unsigned_change} if unsigned_change else {}))
    changes = {"n": another_build}
    if repackaged_change:
        changes["x"] = repackaged_change
    changes["h"] = lambda d: d["tables"].update({"MsiFileHash": hash_rows(members_of(c.cab_r))})
    repackaged = dump(**changes)
    streams = {"Binary.WixUIWixca": "c" * 64}
    return wcv.run(verify_args(c, tmp_path), tables_fn=lambda msi: base if msi.startswith(str(c.unsigned)) else repackaged, streams_fn=lambda msi: dict(streams))


def test_the_verify_job_approves_a_clean_repackage_and_writes_the_list(containers, tmp_path):
    r = verify_with(containers, None, tmp_path)
    assert r["ok"], r["problems"]
    approved = json.loads((tmp_path / "approved-containers.json").read_text())
    assert approved["schema"] == "redevops.approved-containers/1" and approved["manifest_sha256"] == wpm.sha256_file(containers.mpath) and approved["prebuild_run_id"] == "123"
    assert approved["workflow"] == {"run_id": "777", "run_attempt": "1", "sha": "f" * 40}
    assert {k: v["sha256"] for k, v in approved["containers"].items()} == {"msi": wpm.sha256_file(containers.repack / containers.msi_name), "nsis": wpm.sha256_file(containers.repack / containers.nsis_name)}


@pytest.mark.parametrize("name,change", [
    ("an added custom action", lambda d: d["tables"]["CustomAction"]["rows"].append(["Evil", "3138", "powershell.exe", "-enc AAAA"])),
    ("an inline-script custom action replacing the real one", lambda d: d["tables"]["CustomAction"]["rows"].__setitem__(0, ["Wixca", "6", "Binary", "Evil script"])),
    ("a changed property", lambda d: d["tables"]["Property"]["rows"].__setitem__(1, ["ProductName", "Other"])),
    ("an added registry table", lambda d: d["tables"].update({"Registry": {"columns": ["Registry", "Root", "Key"], "rows": [["r", "2", "SOFTWARE\\Run"]]}})),
    ("an added service", lambda d: d["tables"].update({"ServiceInstall": {"columns": ["ServiceInstall", "Name"], "rows": [["s", "evil"]]}})),
    ("a custom action re-pointed to another directory", repoint("CustomAction", 1, "Source", rid("d"))),
    ("a file that is new", lambda d: d["tables"]["File"]["rows"].append(["PathFile_" + rid("9"), "C1", "evil.dll", "5", "4"])),
])
def test_a_repackaged_msi_whose_tables_were_changed_is_refused_by_the_verify_job_and_nothing_is_approved(containers, tmp_path, name, change):
    r = verify_with(containers, change, tmp_path)
    assert not r["ok"] and any(p.startswith("msi tables:") for p in r["problems"]), (name, r["problems"])
    assert not (tmp_path / "approved-containers.json").exists()
    assert json.loads((tmp_path / "container-verify.json").read_text())["ok"] is False


def test_a_repackaged_container_with_a_changed_payload_is_refused_by_the_verify_job_too(containers, tmp_path):
    (containers.cab_r / "evil.dll").write_bytes(b"evil")
    r = verify_with(containers, None, tmp_path)
    assert not r["ok"] and any(p.startswith("content:") for p in r["problems"]) and not (tmp_path / "approved-containers.json").exists()


def approved_world(containers, tmp_path):
    r = verify_with(containers, None, tmp_path)
    assert r["ok"]
    record = tmp_path / "presign-record.json"
    record.write_text(json.dumps({"windows_prebuild": {"run_id": "123", "manifest_sha256": wpm.sha256_file(containers.mpath)}}))
    return argparse.Namespace(approved=str(tmp_path / "approved-containers.json"), manifest=str(containers.mpath), record=str(record), containers=str(containers.repack), arch="x64",
                              prebuild_run_id="123", run_id="777", workflow_sha="f" * 40)


def test_the_signing_job_signs_only_what_the_list_names(containers, tmp_path):
    a = approved_world(containers, tmp_path)
    assert cac.problems(a) == []
    assert cac.main(["--approved", a.approved, "--manifest", a.manifest, "--record", a.record, "--containers", a.containers, "--arch", "x64", "--prebuild-run-id", "123", "--run-id", "777", "--workflow-sha", "f" * 40]) == 0


@pytest.mark.parametrize("name,change,text", [
    ("an MSI whose hash is not on the list", lambda c, a: (c.repack / c.msi_name).write_bytes(b"another msi"), "not the approved one"),
    ("a setup whose hash is not on the list", lambda c, a: (c.repack / c.nsis_name).write_bytes(b"another setup"), "not the approved one"),
    ("a container missing", lambda c, a: (c.repack / c.nsis_name).unlink(), "expected one nsis container, found 0"),
    ("a second installer in the folder", lambda c, a: (c.repack / "Other_x64-setup.exe").write_bytes(b"x"), "expected one nsis container, found 2"),
    ("an MSI under another name", lambda c, a: (c.repack / c.msi_name).rename(c.repack / "Renamed.msi"), "not the approved one"),
    ("another manifest", lambda c, a: setattr(a, "manifest", str(c.tmp / "other-manifest.json")) or (c.tmp / "other-manifest.json").write_text("{}"), "another prebuild manifest"),
    ("another prebuild run", lambda c, a: setattr(a, "prebuild_run_id", "124"), "names prebuild run 123"),
    ("an approval from another run", lambda c, a: setattr(a, "run_id", "778"), "approved by run 777"),
    ("an approval at another workflow sha", lambda c, a: setattr(a, "workflow_sha", "e" * 40), "approved by run 777"),
    ("another architecture", lambda c, a: setattr(a, "arch", "arm64"), "is for 'x64'"),
    ("a list of another schema", lambda c, a: Path(a.approved).write_text(json.dumps({**json.loads(Path(a.approved).read_text()), "schema": "x"})), "schema"),
    ("a list that cannot be read", lambda c, a: Path(a.approved).write_text("not json"), "cannot be read"),
    ("a list with only one container", lambda c, a: Path(a.approved).write_text(json.dumps({**json.loads(Path(a.approved).read_text()), "containers": {"msi": json.loads(Path(a.approved).read_text())["containers"]["msi"]}})), "not exactly a msi and a nsis"),
])
def test_a_container_that_is_not_on_the_approved_list_and_every_mismatch_of_the_list_is_refused(containers, tmp_path, name, change, text):
    a = approved_world(containers, tmp_path)
    change(containers, a)
    bad = cac.problems(a)
    assert bad and any(text in p for p in bad), (name, bad)


def test_the_approved_list_check_opens_no_archive_and_imports_no_installer_code():
    src = (Path(wps.__file__).resolve().parent / "check_approved_containers.py").read_text()
    code = re.sub(r'"""[\s\S]*?"""', "", src, count=1)
    assert not re.search(r"^\s*(import|from)\s+(subprocess|zipfile|tarfile|windows_|msilib|olefile)", code, re.M)
    assert "subprocess" not in code and "extract" not in code.lower()


@pytest.mark.parametrize("arch", SIGNING)
def test_the_container_listing_msiexec_no_longer_hides_a_failed_extraction(arch):
    """Review (d): `msiexec ... || true` let a failed or empty extraction pass; the verify job supersedes it, and the step now fails when msiexec extracts nothing."""
    body = job_text(SIGNING[arch], "repackage")
    line = next(l for l in body.splitlines() if "msiexec /a" in l and not l.lstrip().startswith("#"))
    assert "|| true" not in line and "timeout 180" in line
    assert "msiexec extracted no file from the repackaged MSI" in body


@pytest.mark.parametrize("arch", PREBUILD)
def test_no_checkout_of_a_prebuild_workflow_keeps_the_token(arch):
    """Review (e): the build job's checkout kept it. The build runs no git network command (the packaging scripts have none) and passed without it in the trial."""
    for jname, job in load(PREBUILD[arch])["jobs"].items():
        for s in job["steps"]:
            if str(s.get("uses", "")).startswith("actions/checkout@"):
                assert (s.get("with") or {}).get("persist-credentials") is False, (jname, s)
    for script in ("build-wheelhouse.sh", "build-sidecar.sh", "build-notices.sh", "stage-sidecar.sh"):
        f = Path(wps.__file__).resolve().parents[1] / script
        if f.exists():
            assert not re.search(r"\bgit\s+(fetch|clone|pull|push|ls-remote|submodule)\b", f.read_text()), script



# ── third review: N1 the owner-signed record, N2 the pinned 7-Zip, c) ComponentId, d) file contents, e) nested storage, f) the allowed steps after the login ─────────────────

def test_the_manifest_the_approval_rests_on_is_the_one_the_owner_signed_record_names(containers, tmp_path):
    """N1: the old `verify --record` step disappeared with the check that moved out; nothing near the signature compared the manifest's hash with the owner's record."""
    a = approved_world(containers, tmp_path)
    assert cac.problems(a) == []
    rec = json.loads(Path(a.record).read_text())
    for name, change, text in (
            ("a record that names another manifest", lambda r: r["windows_prebuild"].update(manifest_sha256="0" * 64), "not the one the owner-signed record names"),
            ("a record with no prebuild entry", lambda r: r.pop("windows_prebuild"), "not the one the owner-signed record names"),
            ("a record that names another prebuild run", lambda r: r["windows_prebuild"].update(run_id="999"), "owner-signed record names prebuild run 999")):
        bad = json.loads(json.dumps(rec))
        change(bad)
        Path(a.record).write_text(json.dumps(bad))
        out = cac.problems(a)
        assert any(text in p for p in out), (name, out)
    Path(a.record).write_text("not json")
    assert any("owner-signed record cannot be read" in p for p in cac.problems(a))
    # an approved list made against another manifest than the record's, with the record and the manifest agreeing with each other
    Path(a.record).write_text(json.dumps(rec))
    approved = json.loads(Path(a.approved).read_text())
    approved["manifest_sha256"] = "1" * 64
    Path(a.approved).write_text(json.dumps(approved))
    assert any("another prebuild manifest" in p or "not the one the owner-signed record names" in p for p in cac.problems(a))
    a.arch = "arm64"                                                      # the arm64 record keeps its entry under another key
    assert cac.problems(a)


@pytest.mark.parametrize("arch", SIGNING)
def test_sign_container_checks_the_manifest_against_the_signed_record_before_the_login(arch):
    sc = steps_of(SIGNING[arch], "sign-container")
    rec = ARCHS[arch][2]
    verify_record = next(i for i, s in enumerate(sc) if "presign_record.py verify" in run_of(s))
    checks = [i for i, s in enumerate(sc) if "check_approved_containers.py" in run_of(s)]
    assert verify_record < checks[0] < login_index(sc)                                   # the record's signature is verified first, then the manifest is compared with it
    for i in checks:
        assert f"--record dispatch/packaging/signing/presign/{rec}" in run_of(sc[i])


# N2: the 7-Zip that opens the repackaged archives
SEVEN = {"x64": ("7z2606-x64.exe", "9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec"),
         "arm64": ("7z2606-arm64.exe", "036a00d478ef81f4b4b85fb37b0f934d558341f3f51aa7d36d2a26454740e625")}


@pytest.mark.parametrize("arch", SIGNING)
@pytest.mark.parametrize("job", ["verify-containers", "verify-signed"])
def test_the_job_that_opens_the_repackaged_archives_uses_a_hash_pinned_7zip_of_version_25_or_later(arch, job):
    steps = steps_of(SIGNING[arch], job)
    asset, sha = SEVEN[arch]
    i = next(k for k, s in enumerate(steps) if "Provision 7-Zip" in str(s.get("name")))
    body = run_of(steps[i])
    assert f"/releases/download/26.06/{asset}" in body and f"$want = '{sha}'" in body
    assert body.index("-ne $want") < body.index("Start-Process") and "throw" in body                # the hash is compared, and refused, before the installer runs
    assert re.search(r"26\.06", body) and int(re.search(r"download/(\d+)\.", body).group(1)) >= 25
    user = next(k for k, s in enumerate(steps) if "windows_container_verify.py" in run_of(s) or "windows_post_sign.py" in run_of(s))
    assert i < user
    use = run_of(steps[user])
    assert "7z-pinned" in use and ("--seven-zip" in use)
    whole = job_text(SIGNING[arch], job)
    for runner_copy in ("Program Files/7-Zip", "Program Files\\7-Zip", "ProgramFiles"):
        assert runner_copy not in whole, (arch, job, runner_copy)
    assert "azure" not in whole and "id-token" not in whole


def test_the_pinned_7zip_hashes_are_the_published_ones_and_are_in_the_freeze_checklist():
    procedure = (Path(wps.__file__).resolve().parent / "SIGNING-PROCEDURE-R0PRIME.md").read_text()
    for asset, sha in SEVEN.values():
        assert sha in procedure and asset in procedure
    assert "7-Zip 26.06" in procedure


def test_post_sign_extracts_only_with_the_pinned_7zip_when_it_is_given_one(tmp_path, monkeypatch):
    monkeypatch.setattr(wps, "PINNED_SEVEN_ZIP", str(tmp_path / "missing" / "7z.exe"))
    with pytest.raises(wpm.Refuse, match="pinned 7-Zip"):
        wps.seven_zip()
    exe = tmp_path / "7z.exe"
    exe.write_text("x")
    monkeypatch.setattr(wps, "PINNED_SEVEN_ZIP", str(exe))
    assert wps.seven_zip() == str(exe)


# c) ComponentId

def comp_dump(ids):
    d = dump()
    d["tables"]["Component"]["rows"] = [[f"C{i}", g, "INSTALLDIR", "0", "", "Path"] for i, g in enumerate(ids)]
    return d


V5 = "{E56F056B-AEDB-58E0-9D3F-30A6023028EE}"
V4 = ["{A1B2C3D4-0001-4000-8000-000000000001}", "{A1B2C3D4-0002-4000-8000-000000000002}"]


@pytest.mark.parametrize("name,ids,text", [
    ("an empty id", [V5, ""], "empty ComponentId"),
    ("a repeated id", [V5, V4[0], V4[0]], "used twice"),
    ("the nil GUID", [V5, "{00000000-0000-0000-0000-000000000000}"], "not a version 4 or version 5 GUID"),
    ("not a GUID", [V5, "{G2}"], "not a version 4 or version 5 GUID"),
    ("a lower-case GUID", [V5, V4[0].lower()], "not a version 4 or version 5 GUID"),
    ("a version 1 GUID (a hand-picked one)", [V5, "{6B29FC40-CA47-11D1-B31D-00A0C90F8FBC}"], "not a version 4 or version 5 GUID"),
])
def test_a_component_id_that_is_empty_repeated_nil_or_not_a_bundler_guid_is_refused_not_ignored(name, ids, text):
    r = wmt.compare(comp_dump([V5] + V4), comp_dump(ids), MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})
    assert not r["ok"] and any(text in p for p in r["problems"]), (name, r["problems"])


def test_the_name_based_component_ids_must_be_the_same_in_both_msis_and_the_random_ones_may_differ():
    ok = wmt.compare(comp_dump([V5] + V4), comp_dump([V5, "{C9D8E7F6-1111-4222-9333-444444444441}", "{C9D8E7F6-2222-4222-9333-444444444442}"]), MANIFEST,
                     {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})
    assert not [p for p in ok["problems"] if "Component" in p and "ComponentId" in p]
    changed = wmt.compare(comp_dump([V5] + V4), comp_dump(["{E56F056B-AEDB-58E0-9D3F-30A6023028EF}"] + V4), MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})
    assert any("version-5" in p for p in changed["problems"])
    fewer = wmt.compare(comp_dump([V5] + V4), comp_dump([V5, V4[0]]), MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})
    assert not fewer["ok"]
    nocomp = dump()
    nocomp["tables"].pop("Component")
    assert any("no Component table" in p for p in wmt.compare(dump(), nocomp, MANIFEST, {"Binary.x": "1" * 64}, {"Binary.x": "1" * 64})["problems"])


# d) which file holds which content, and e) the MsiFileHash rows

def swap_members(c):
    a, b = c.cab_r / ("PathFile_I" + "1" * 32), c.cab_r / ("PathFile_I" + "4" * 32)
    x, y = a.read_bytes(), b.read_bytes()
    a.write_bytes(y)
    b.write_bytes(x)


def test_contents_permuted_among_the_files_of_a_repackaged_msi_are_refused(containers, tmp_path):
    """The set of cabinet hashes is unchanged by swapping two files' contents; the File row -> member hash mapping is not."""
    swap_members(containers)
    r = verify_with(containers, None, tmp_path)
    assert not r["ok"] and any(p.startswith("file contents:") for p in r["problems"]), r["problems"]
    assert not any(p.startswith("content:") for p in r["problems"])                           # the old, set-based check could not see it
    assert not (tmp_path / "approved-containers.json").exists()


def test_the_file_to_content_mapping_ties_a_payload_to_its_signed_file(containers, tmp_path):
    (containers.cab_r / "Path").write_bytes(sign(containers.world.files["redevops-sidecar.exe"]))                  # the launcher's place now holds the (signed) sidecar
    r = verify_with(containers, None, tmp_path)
    assert not r["ok"] and any("file contents" in p for p in r["problems"])


def test_an_msi_file_hash_that_is_not_the_md5_of_its_file_is_refused(containers, tmp_path):
    def wrong(d):
        d["tables"]["MsiFileHash"]["rows"][0][2] = "12345"
    base = dump(h=lambda d: d["tables"].update({"MsiFileHash": hash_rows(members_of(containers.cab_u))}))
    repackaged = dump(n=another_build, h=lambda d: d["tables"].update({"MsiFileHash": hash_rows(members_of(containers.cab_r))}), w=wrong)
    r = wcv.run(verify_args(containers, tmp_path), tables_fn=lambda msi: base if msi.startswith(str(containers.unsigned)) else repackaged, streams_fn=lambda msi: {"Binary.WixUIWixca": "c" * 64})
    assert not r["ok"] and any("is not the MD5 of the file's content" in p for p in r["problems"]), r["problems"]


def test_a_file_without_a_member_and_a_member_without_a_file_are_refused(containers, tmp_path):
    (containers.cab_r / "Rogue.dll").write_bytes(b"x")
    r = verify_with(containers, None, tmp_path)
    assert any("no File row names it" in p for p in r["problems"])
    (containers.cab_r / "Rogue.dll").unlink()
    (containers.cab_r / "PathFile_I" + "1" * 32 if False else containers.cab_r / ("PathFile_I" + "1" * 32)).unlink()
    r = verify_with(containers, None, tmp_path)
    assert any("no member of that name in the cabinet" in p for p in r["problems"])


def test_the_md5_parts_are_what_the_real_msi_stores():
    assert wmt.md5_parts(bytes(range(16))) == [str(x) for x in struct.unpack("<4i", bytes(range(16)))]
    assert wmt.md5_parts(hashlib.md5(b"x").digest())[0].lstrip("-").isdigit()


# e) nested storage

def fake_seven_with(tmp_path, entries):
    seven = tmp_path / "7z-nested"
    lines = ["#!/usr/bin/env python3", "import sys, os", "out=[a for a in sys.argv if a.startswith('-o')][0][2:]", "os.makedirs(out, exist_ok=True)"]
    for name in entries:
        lines += [f"os.makedirs(os.path.dirname(os.path.join(out, {name!r})) or out, exist_ok=True)", f"open(os.path.join(out, {name!r}), 'wb').write(b'x')"]
    seven.write_text("\n".join(lines) + "\n")
    seven.chmod(seven.stat().st_mode | stat.S_IXUSR)
    return str(seven)


def test_an_msi_with_a_sub_storage_is_refused_instead_of_being_compared_at_the_top_level_only(tmp_path):
    flat = fake_seven_with(tmp_path, ["Binary.A", "app.cab", "!Property"])
    assert wmt.streams(flat, str(tmp_path / "x.msi")) == {"Binary.A": wpm.sha256_bytes(b"x")}
    for entries in (["Binary.A", "Transform1/Binary.B"], ["Binary.A", "!_Storages"], ["Binary.A", "Sub.mst/!Property"]):
        with pytest.raises(wpm.Refuse, match="sub-storage|_Storages"):
            wmt.streams(fake_seven_with(tmp_path, entries), str(tmp_path / "x.msi"))
    with pytest.raises(wpm.Refuse, match="sub-storage|_Storages"):
        wcc.msi_content(fake_seven_with(tmp_path, ["Binary.A", "app.cab", "Sub/Binary.C"]), str(tmp_path / "x.msi"), str(tmp_path / "work"))


# f) the only steps that may follow the login

ALLOWED_USES_AFTER_LOGIN = {"actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"}


@pytest.mark.parametrize("arch", SIGNING)
@pytest.mark.parametrize("job", ["sign-inner", "sign-container"])
def test_only_the_upload_of_the_results_may_be_a_uses_step_after_the_login(arch, job):
    """Review f): the post-login test scanned `run:` text; a composite or local action after the login would have run unseen. An explicit allowlist: exactly the pinned upload-artifact."""
    steps = steps_of(SIGNING[arch], job)
    after = steps[login_index(steps) + 1:]
    for s in after:
        if "uses" in s:
            assert s["uses"] in ALLOWED_USES_AFTER_LOGIN, (arch, job, s["uses"])
            assert s["uses"].startswith("actions/upload-artifact@") and "name" in s["with"]
    assert any("uses" in s for s in after)                                               # the results are uploaded after the signing
    for s in after:
        assert "working-directory" not in s and "shell" not in s or s.get("shell") in (None, "bash"), (arch, job, s.get("name"))
