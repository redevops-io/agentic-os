"""packaging/acceptance/privacy_scan.py is the scan of every file to be published. A scan that has nothing to look for, or whose matcher is broken, says "clean" about
anything: it refuses to run without personal terms, proves it finds each term it was given before it reports, and writes the result in the retention check's format."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCAN = Path(__file__).resolve().parent.parent / "packaging" / "acceptance" / "privacy_scan.py"
ACCOUNT = "zq-account-name"
TERMS = ["Pat Example Person", "pexample.local.part"]


def scan(tmp_path, members, terms=TERMS, account=ACCOUNT):
    z = tmp_path / "published.zip"
    with zipfile.ZipFile(z, "w") as f:
        for name, data in members.items():
            f.writestr(name, data)
    tf = tmp_path / "terms.txt"
    tf.write_text("\n".join(terms) + "\n", encoding="utf-8")
    out = tmp_path / "out.json"
    p = subprocess.run([sys.executable, "-I", "-B", str(SCAN), account, str(tf), str(out), str(z)], capture_output=True, text=True, timeout=120)
    return p, (json.loads(out.read_text()) if out.is_file() else None)


def test_a_clean_file_is_scanned_and_reported_in_the_retention_format(tmp_path):
    p, doc = scan(tmp_path, {"a.txt": b"nothing personal here", "b/c.txt": b"also nothing"})
    assert p.returncode == 0, p.stderr
    assert doc["schema"] == "redevops.privacy-scan/1" and doc["files"] == 1 and doc["members"] >= 2 and doc["findings"] == [] and doc["installers_not_opened"] == []
    assert doc["control_planted_terms_found"] is True and doc["terms"] >= 5


@pytest.mark.parametrize("secret", [b"x " + ACCOUNT.encode() + b" y", b"home /Users/" + ACCOUNT.encode() + b"/proj", b"by Pat Example Person", b"mail pexample.local.part@example.com",
                                    ("Pat Example Person").encode("utf-16-le")])
def test_a_planted_personal_term_is_a_finding_and_a_failure(tmp_path, secret):
    p, doc = scan(tmp_path, {"a.txt": b"fine", "deep/b.bin": b"\x00\x01" + secret})
    assert p.returncode == 1 and doc["findings"], p.stdout


def test_a_planted_credential_shape_is_a_finding(tmp_path):
    token = b"ghp_" + b"A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    p, doc = scan(tmp_path, {"cfg.txt": b"token=" + token})
    assert p.returncode == 1 and any(f.get("kind") == "github-token" for f in doc["findings"])


@pytest.mark.parametrize("terms", [[], ["only one"]])
def test_a_scan_with_too_few_terms_does_not_run(tmp_path, terms):
    p, doc = scan(tmp_path, {"a.txt": b"fine"}, terms=terms)
    assert p.returncode != 0 and doc is None and "nothing to look for" in p.stderr


def test_no_personal_term_is_written_in_the_script():
    text = SCAN.read_text(encoding="utf-8")
    assert "EXTRA = [" in text and "TERMS_FILE" in text
    assert not re.search(r"/Users/[A-Za-z]", text)                   # no home folder of anybody is written in the script


def test_the_installer_scan_has_no_pin_of_its_own():
    """The only bytes this scan hides from the identity terms are the publication gate's owner-approved exact pins (scripts/release/privacy_scan.py, EXACT PINS;
    PX-5 (b) names the desktop installers' notices file), read from that module: no pin, hash, offset, allowlist or second list of terms is written here, so a
    pin is reviewed, and expires, in one place."""
    text = SCAN.read_text(encoding="utf-8")
    assert not re.search(r"[0-9a-f]{64}", text)                                    # no pinned hash of its own
    assert "FilePin(" not in text and "NOTICES_FILE_PINS = " not in text and "LICENSE_PASSAGE_SHA256" not in text
    assert "allowlist" not in text.lower() and "denylist" not in text.lower()          # its only list of terms is the owner's terms file
    assert "REL.NOTICES_FILE_PINS" in text and "REL.PINS_REVIEW_BY" in text          # the pins and their review date are the publication gate's


def _own_passage():
    """The pinned authorship paragraph of this repository's LICENSE.md and an account name it contains, read at run time (nothing personal is written in this test)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("rel_scan_for_test", SCAN.parent.parent.parent / "scripts" / "release" / "privacy_scan.py")
    rel = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = rel
    spec.loader.exec_module(rel)
    passage = rel.license_passage(SCAN.parent.parent.parent / "LICENSE.md")
    if passage is None:
        pytest.skip("LICENSE.md carries no pinned authorship paragraph")
    m = re.search(rb"`([A-Za-z0-9-]{3,})`", passage)
    if not m:
        pytest.skip("the pinned paragraph names no account in backticks")
    return passage, m.group(1).decode()


def scan_files(tmp_path, account, files):
    """files: {top-level file name: {member: bytes}}, each written as a zip under that name."""
    paths = []
    for name, members in files.items():
        path = tmp_path / name
        with zipfile.ZipFile(path, "w") as f:
            for m, data in members.items():
                f.writestr(m, data)
        paths.append(str(path))
    tf = tmp_path / "terms.txt"
    tf.write_text("\n".join(TERMS) + "\n", encoding="utf-8")
    out = tmp_path / "out.json"
    p = subprocess.run([sys.executable, "-I", "-B", str(SCAN), account, str(tf), str(out), *paths], capture_output=True, text=True, timeout=120)
    return p, json.loads(out.read_text())


def licence(passage, extra=b""):
    return b"Licence\n\n" + passage + b"\n\nMore text." + extra


def test_the_pinned_licence_paragraph_is_hidden_inside_a_desktop_installer_and_nowhere_else(tmp_path):
    passage, account = _own_passage()
    p, doc = scan_files(tmp_path, account, {"notes.zip": {"Licenses/LICENSE.md": licence(passage)}, "app.exe": {"Licenses/LICENSE.md": licence(passage)}})
    where = {f["where"].split("!")[0] for f in doc["findings"]}
    assert "notes.zip" in where and "app.exe" not in where, doc["findings"]
    assert doc["exact_pins_applied"].get("PX-3", 0) >= 1 and p.returncode == 1


def test_the_same_term_outside_the_pinned_paragraph_is_still_a_finding_in_an_installer(tmp_path):
    passage, account = _own_passage()
    p, doc = scan_files(tmp_path, account, {"app.exe": {"Licenses/LICENSE.md": licence(passage, b"\nmaintainer " + account.encode() + b"\n")}})
    assert p.returncode == 1 and any(f.get("pattern") == account for f in doc["findings"]), doc["findings"]


def test_a_paragraph_one_byte_different_from_the_pin_is_a_finding(tmp_path):
    passage, account = _own_passage()
    p, doc = scan_files(tmp_path, account, {"app.exe": {"Licenses/LICENSE.md": licence(passage.replace(b"commits", b"commitz", 1))}})
    assert p.returncode == 1 and any(f.get("pattern") == account for f in doc["findings"]), doc["findings"]


KEY = ("-----BEGIN " + "PRIVATE KEY-----\n" + "QUJD" * 16 + "\n-----END " + "PRIVATE KEY-----\n").encode()   # built at run time, as in test_privacy_scan.py


def test_a_private_key_in_a_text_member_is_a_finding(tmp_path):
    p, doc = scan(tmp_path, {"conf/key.pem": KEY})
    assert p.returncode == 1 and any(f.get("kind") == "private-key-with-body" for f in doc["findings"])


def test_a_self_test_key_inside_a_binary_library_is_not_a_finding(tmp_path):
    p, doc = scan(tmp_path, {"lib/libgnutls.so.30": b"\x7fELF\x00\x00" + KEY + b"\x00"})
    assert not any(f.get("kind") == "private-key-with-body" for f in doc["findings"]), doc["findings"]


# PX-6 (owner decision W1-b, 2026-12-30): the context-runtime v0.7.5 authorship paragraph, by its sha256 in the publication gate's NOTICES_PASSAGE_SHA256,
# hidden from the identity terms only inside a licence/notices member of a desktop installer. The real paragraph is not in this repository, so these tests
# run the scanner from a copy of the two scripts and LICENSE.md in which that one hash is replaced by the hash of a synthetic paragraph.
def _px6_layout(tmp_path, account):
    import hashlib, shutil
    root = tmp_path / "repo"
    (root / "packaging" / "acceptance").mkdir(parents=True)
    (root / "scripts" / "release").mkdir(parents=True)
    shutil.copy(SCAN, root / "packaging" / "acceptance" / "privacy_scan.py")
    shutil.copy(SCAN.parent.parent.parent / "LICENSE.md", root / "LICENSE.md")
    rel = (SCAN.parent.parent.parent / "scripts" / "release" / "privacy_scan.py").read_text(encoding="utf-8")
    para = ("All authoring commits in this repository are by a synthetic maintainer `" + account + "` for this test only.").encode()
    m = re.search(r'^NOTICES_PASSAGE_SHA256 = \("([0-9a-f]{64})",\)$', rel, re.M)
    assert m, "the publication gate holds one PX-6 hash"
    (root / "scripts" / "release" / "privacy_scan.py").write_text(rel.replace(m.group(1), hashlib.sha256(para).hexdigest()), encoding="utf-8")
    return root / "packaging" / "acceptance" / "privacy_scan.py", para


def _px6_scan(tmp_path, account, files):
    scan_copy, para = _px6_layout(tmp_path, account)
    paths = []
    for name, members in files.items():
        path = tmp_path / name
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as f:   # compressed, as installers are: PX-6 never hides a container's raw bytes
            for m, data in members.items():
                f.writestr(m, data(para) if callable(data) else data)
        paths.append(str(path))
    tf = tmp_path / "terms.txt"
    tf.write_text("\n".join(TERMS) + "\n", encoding="utf-8")
    out = tmp_path / "out.json"
    p = subprocess.run([sys.executable, "-I", "-B", str(scan_copy), account, str(tf), str(out), *paths], capture_output=True, text=True, timeout=120)
    return p, json.loads(out.read_text())


def test_px6_paragraph_is_hidden_in_a_notices_member_of_a_desktop_installer(tmp_path):
    _own_passage()                                                            # PX-6, like PX-3, holds only while LICENSE.md carries a pinned wording
    p, doc = _px6_scan(tmp_path, ACCOUNT, {"app.exe": {"Licenses/THIRD_PARTY_NOTICES.txt": lambda para: b"Notices\n\n" + para + b"\n\nMore.",
                                                       "sidecar/_internal/THIRD_PARTY_NOTICES.txt": lambda para: b"x\r\n\r\n" + para + b"\r\n"}})
    assert p.returncode == 0 and doc["findings"] == [], doc["findings"]
    assert doc["exact_pins_applied"].get("PX-6") == 2


@pytest.mark.parametrize("member", ["Licenses/README.txt", "bin/app.dll", "Licenses/THIRD_PARTY_NOTICES.txt.bak"])
def test_px6_paragraph_in_any_other_member_is_a_finding(tmp_path, member):
    _own_passage()
    p, doc = _px6_scan(tmp_path, ACCOUNT, {"app.exe": {member: lambda para: b"x\n\n" + para + b"\n\ny"}})
    assert p.returncode == 1 and any(f.get("pattern") == ACCOUNT for f in doc["findings"]), doc["findings"]


def test_px6_paragraph_outside_a_desktop_installer_is_a_finding(tmp_path):
    _own_passage()
    p, doc = _px6_scan(tmp_path, ACCOUNT, {"evidence.zip": {"THIRD_PARTY_NOTICES.txt": lambda para: b"x\n\n" + para + b"\n\ny"}})
    assert p.returncode == 1 and any(f.get("pattern") == ACCOUNT for f in doc["findings"]), doc["findings"]


@pytest.mark.parametrize("variant", [lambda para: b"x\n\n" + para.replace(b"synthetic", b"synthetiq") + b"\n\ny",   # one byte different
                                     lambda para: b"x\n\n" + para + b" And more words.\n\ny",                   # part of a longer paragraph
                                     lambda para: b"x\n\n" + para + b"\n\nmaintainer " + ACCOUNT.encode() + b"\n"])   # the term elsewhere in the same file
def test_px6_only_the_exact_whole_paragraph_is_hidden(tmp_path, variant):
    _own_passage()
    p, doc = _px6_scan(tmp_path, ACCOUNT, {"app.exe": {"Licenses/THIRD_PARTY_NOTICES.txt": variant}})
    assert p.returncode == 1 and any(f.get("pattern") == ACCOUNT for f in doc["findings"]), doc["findings"]


def test_px6_never_hides_a_credential_inside_the_paragraph(tmp_path):
    _own_passage()
    token = b"ghp_" + b"A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    p, doc = _px6_scan(tmp_path, ACCOUNT, {"app.exe": {"Licenses/THIRD_PARTY_NOTICES.txt": lambda para: b"x\n\n" + para + b"\n\ntoken=" + token}})
    assert p.returncode == 1 and any(f.get("kind") == "github-token" for f in doc["findings"])


def test_px6_never_hides_the_raw_bytes_of_an_uncompressed_container(tmp_path):
    _own_passage()
    scan_copy, para = _px6_layout(tmp_path, ACCOUNT)
    path = tmp_path / "app.exe"
    with zipfile.ZipFile(path, "w") as f:                                     # stored: the paragraph is readable in the container's own bytes
        f.writestr("Licenses/THIRD_PARTY_NOTICES.txt", b"x\n\n" + para + b"\n\ny")
    tf = tmp_path / "terms.txt"
    tf.write_text("\n".join(TERMS) + "\n", encoding="utf-8")
    out = tmp_path / "out.json"
    p = subprocess.run([sys.executable, "-I", "-B", str(scan_copy), ACCOUNT, str(tf), str(out), str(path)], capture_output=True, text=True, timeout=120)
    doc = json.loads(out.read_text())
    assert p.returncode == 1 and [f["where"] for f in doc["findings"] if f.get("pattern") == ACCOUNT] == ["app.exe"], doc["findings"]
