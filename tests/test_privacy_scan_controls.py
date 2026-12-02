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


def test_the_installer_scan_shares_no_pin_or_exception_with_the_publication_gate():
    """scripts/release/privacy_scan.py carries exact pins (PX-1, PX-3) for the publication gate. This scan, which opens installers, imports nothing from it and has none."""
    text = SCAN.read_text(encoding="utf-8")
    assert not re.search(r"PX-\d|pins_applied|scripts[./]release|import privacy_scan", text)
    assert "allowlist" not in text.lower() and "denylist" not in text.lower()          # its only list of terms is the owner's terms file, and a finding is never waived
