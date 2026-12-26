"""The one component both Windows installers of desktop 0.1.12 listed in NOTICES_MISSING.json (native-packaging runs 51958632399 and
51965184793), which scripts/release/source_gate.py refuses: SQLite (sqlite3.dll of CPython's Windows distribution), with no version.

  * packaging/sbom/analyze.py now reads the version from the shipped file: CPython's PC/sqlite3.rc writes the version of the SQLite source
    it builds into the DLL's version resource (FILEVERSION and the FileVersion string, 3.49.1.0 for SQLite 3.49.1). The SQLITE_SOURCE_ID
    the file carries is recorded as the property redevops:source-id.
  * components.json names SQLite 3.49.1's own public-domain dedication (texts/sqlite-3.49.1-dedication.txt, taken from that release's
    amalgamation; texts/MANIFEST.json: source, extraction, digests), for that version and that source identification only: a sqlite3.dll
    of another release, or one whose version could not be read, is reported as missing again.

Offline. The real components.json and texts/ are used, so a change to either is tested here too.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import struct
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
N = ROOT / "packaging" / "notices"
sys.path.insert(0, str(ROOT / "packaging"))

from sbom import analyze, cyclonedx  # noqa: E402
from sbom.archive import Archive  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_wsn_{name}", N / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


gen = _load("generate_notices")
chk = _load("check_notices_vs_sbom")
fetch = _load("fetch_reference_texts")

TEXT = "sqlite-3.49.1-dedication.txt"
TEXT_SHA256 = "a4073095982a84421da1a1e49bd26e97ba1a09c2de5dda5eac776cd4a420d41a"
SOURCE_ID = "2025-02-18 13:38:58 873d4e274b4988d260ba8354a9718324a1c26187a4ab4c1cc0227c03d0f10e70"   # SQLite 3.49.1 (sqlite.org release log)
OTHER_ID = "2025-07-30 19:33:53 4d8adfb30e03f9cf27f800a2c1ba3c48fb4ca1b08b0f5ed59a4d5ecbf45e20a3"
INVENTORY = {"pyinstaller": {"name": "pyinstaller", "version": "6.22.3", "norm": "pyinstaller", "source": "test", "licence": {"expression": "GPL-2.0-or-later"},
                             "top_level": ["PyInstaller"], "requires": [], "wheel_sha256": "ab" * 32, "wheel_file": "pyinstaller-6.22.3.whl"}}


def fake_dll(fixed=(3, 49, 1, 0), text="3.49.1.0", source_id=SOURCE_ID, libversion="3.49.1") -> bytes:
    """The parts of a sqlite3.dll that matter here: a PE signature, CPython's version resource (VS_FIXEDFILEINFO + FileVersion
    string), the sqlite3_version string and SQLITE_SOURCE_ID."""
    b = bytearray(b"MZ" + b"\x00" * 62)
    if text is not None:
        b += "FileVersion".encode("utf-16-le") + b"\x00\x00"
        b += b"\x00" * ((-len(b)) % 4)
        b += text.encode("utf-16-le") + b"\x00\x00"
        b += b"\x00" * ((-len(b)) % 4)
    if fixed is not None:
        b += struct.pack("<IIII", 0xFEEF04BD, 0x10000, (fixed[0] << 16) | fixed[1], (fixed[2] << 16) | fixed[3])
    b += b"@@@@" + libversion.encode() + b"\x00" + source_id.encode() + b"\x00"   # padding before sqlite3_version[], as in the real file
    return bytes(b)


def archive_with(dll: bytes | None):
    class Bytes(Archive):
        pkg = ["sidecar_main", "python312.dll", "_sqlite3.pyd", "sqlite3.dll"]
        pyz = ["sqlite3"]
        source = "bytes"
        has_bytes = True

        def read(self, name):
            return dll if name == "sqlite3.dll" else b"MZ"
    return Bytes()


def sqlite_row(version="3.49.1", source_id=SOURCE_ID):
    """The SBOM row generate_sbom.py writes for the Windows sidecar's sqlite3.dll."""
    props = [{"name": "redevops:key", "value": "sqlite:sqlite3.dll"}]
    if source_id:
        props.append({"name": "redevops:source-id", "value": source_id})
    row = {"type": "library", "name": "SQLite", "licenses": [{"license": {"name": "Public domain (declared by the SQLite project)"}}],
           "properties": props, "bom-ref": "rdo:sqlite:sqlite3.dll"}
    if version:
        row |= {"version": version, "purl": f"pkg:generic/sqlite@{version}"}
    return row


def notices(tmp_path, rows):
    sbom = tmp_path / "sbom.json"
    sbom.write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.5", "components": rows}), encoding="utf-8")
    out = tmp_path / "notices"
    records, missing = gen.run(sbom, [], [], N / "texts", N / "components.json", out, "t", [], platform="windows")
    return records, missing, out, sbom


# ------------------------------------------------------------------------------------------------ reading the version from the file
def test_the_version_resource_cpython_writes_gives_the_sqlite_version():
    assert analyze.sqlite_pe_version(fake_dll()) == ("3.49.1", "")
    assert analyze.sqlite_pe_version(fake_dll((3, 8, 11, 1), "3.8.11.1")) == ("3.8.11.1", "")   # a fourth number other than 0 is SQLite's own


def test_a_version_resource_that_disagrees_with_itself_gives_no_version():
    v, why = analyze.sqlite_pe_version(fake_dll((3, 49, 1, 0), "3.50.4.0"))
    assert v is None and "3.49.1.0" in why and "3.50.4.0" in why
    v, why = analyze.sqlite_pe_version(fake_dll(text=None))
    assert v is None and "(none)" in why
    assert analyze.sqlite_pe_version(fake_dll(fixed=None)) == (None, "")      # no resource at all
    assert analyze.sqlite_pe_version(b"not a PE file") == (None, "")


def test_with_the_bytes_the_component_carries_the_version_and_the_source_id_read_from_the_file():
    c = analyze.analyze(archive_with(fake_dll()), INVENTORY, {"python_version": "3.12.10"}).comps["sqlite:sqlite3.dll"]
    assert c.version == "3.49.1" and c.purl == "pkg:generic/sqlite@3.49.1"
    assert c.props["redevops:source-id"] == SOURCE_ID
    assert any("VS_FIXEDFILEINFO" in e and "3.49.1" in e for e in c.evidence)
    assert any('"3.49.1" (sqlite3_libversion)' in e for e in c.evidence)
    assert not any("version" in x for x in c.limitations)


def test_the_file_wins_over_a_facts_file_and_the_difference_is_recorded():
    c = analyze.analyze(archive_with(fake_dll()), INVENTORY, {"python_version": "3.12.10", "sqlite_version": "3.45.1"}).comps["sqlite:sqlite3.dll"]
    assert c.version == "3.49.1" and any("3.45.1" in x and "3.49.1" in x for x in c.limitations)


def test_a_disagreeing_resource_records_no_version_even_with_a_facts_file():
    c = analyze.analyze(archive_with(fake_dll((3, 49, 1, 0), "3.50.4.0")), INVENTORY,
                        {"python_version": "3.12.10", "sqlite_version": "3.49.1"}).comps["sqlite:sqlite3.dll"]
    assert c.version is None and c.purl is None and any("disagree" in x for x in c.limitations)


# ------------------------------------------------------------------------------------------------ the notices: match
def test_the_entry_names_the_dedication_for_one_version_and_one_source():
    sc = next(s for s in json.loads((N / "components.json").read_text())["static_components"] if s["name"] == "sqlite")
    assert sc["texts"] == [TEXT] and sc["for_versions"] == ["3.49.1"] and sc["for_source_ids"] == [SOURCE_ID]
    assert sc["decision"] == "D-LIC-6" and "missing_reason" not in sc
    assert sc["licence_applies"].startswith("Public domain (the SQLite authors' dedication)")
    assert "not from the shipped binary" in sc["unverified"] and "counsel (D-LIC-6)" in sc["unverified"]


def test_the_text_is_the_recorded_file_and_is_the_dedication():
    data = (N / "texts" / TEXT).read_bytes()
    man = json.loads((N / "texts" / "MANIFEST.json").read_text())["files"][TEXT]
    assert hashlib.sha256(data).hexdigest() == man["sha256"] == TEXT_SHA256 and len(data) == man["bytes"]
    assert "cpython-source-deps/cb7a3997059739fe9c63b2819aeda7c6907510ef/sqlite3.c" in man["source"]
    assert fetch.SQLITE_C_SHA3 in man["extracted"] and man["source_sha256"]
    text = data.decode()
    assert "The author disclaims copyright to this source code." in text and "May you share freely, never taking more than you give." in text
    assert "This header file defines" not in text


def test_matching_version_and_source_print_the_dedication_and_nothing_is_missing(tmp_path):
    records, missing, out, sbom = notices(tmp_path, [sqlite_row()])
    assert missing == [] and json.loads((out / "NOTICES_MISSING.json").read_text()) == []
    rec = next(r for r in records if r["name"] == "SQLite")
    assert rec["status"] == "text-found" and rec["decision"] == "D-LIC-6"
    tp = (out / "THIRD_PARTY_NOTICES.txt").read_text()
    sect = tp.split("] SQLite 3.49.1\n", 1)[1]
    assert "File: texts/sqlite-3.49.1-dedication.txt" in sect and "May you do good and not evil." in sect
    assert "Licence that applies here: Public domain (the SQLite authors' dedication)" in sect
    assert chk.check(sbom, out / "notices-report.json", None, []) == []


# ------------------------------------------------------------------------------------------------ the notices: mismatch
@pytest.mark.parametrize("version,source_id,says", [
    ("3.50.4", SOURCE_ID, "3.50.4"),             # another release
    ("", SOURCE_ID, "(no version)"),             # the version could not be read
    ("3.49.1", OTHER_ID, OTHER_ID),              # the same version number, built from other source
    ("3.49.1", "", "(no source identification read)"),
])
def test_another_or_an_unread_sqlite_is_missing_again(tmp_path, version, source_id, says):
    records, missing, out, _ = notices(tmp_path, [sqlite_row(version, source_id)])
    assert [m["name"] for m in missing] == ["SQLite"]
    m = json.loads((out / "NOTICES_MISSING.json").read_text())
    assert len(m) == 1 and m[0]["decision"] == "D-LIC-6" and m[0]["files"] == []
    assert any(says in r and "update the entry" in r for r in m[0]["reasons"])
    assert "May you do good and not evil." not in (out / "THIRD_PARTY_NOTICES.txt").read_text()


# ------------------------------------------------------------------------------------------------ end to end: shipped bytes -> SBOM -> notices
def _sbom_from(tmp_path, dll):
    """The SQLite row of the SBOM generate_sbom.py writes (packaging/sbom/cyclonedx.py) for an archive holding this sqlite3.dll."""
    res = analyze.analyze(archive_with(dll), INVENTORY, {"python_version": "3.12.10"})
    return cyclonedx.component(res.comps["sqlite:sqlite3.dll"])


def test_end_to_end_the_shipped_3_49_1_file_needs_no_missing_entry(tmp_path):
    _, missing, _, _ = notices(tmp_path, [_sbom_from(tmp_path, fake_dll())])
    assert missing == []


def test_end_to_end_a_new_sqlite_shows_up_as_missing(tmp_path):
    _, missing, _, _ = notices(tmp_path, [_sbom_from(tmp_path, fake_dll((3, 50, 4, 0), "3.50.4.0", OTHER_ID, "3.50.4"))])
    assert [m["name"] for m in missing] == ["SQLite"]


# ------------------------------------------------------------------------------------------------ the extraction
def _amalgamation(header_comment: bytes) -> bytes:
    return b"/* amalgamation banner */\n" + fetch.SQLITE_H_BEGIN + header_comment + b"#ifndef SQLITE3_H\n"


def test_the_extraction_takes_the_dedication_only_from_a_file_with_the_published_digest():
    comment = (N / "texts" / TEXT).read_bytes() + b"** This header file defines the interface\n*/\n"
    data = _amalgamation(comment)
    text, how = fetch.sqlite_dedication(data, hashlib.sha3_256(data).hexdigest())
    assert text == (N / "texts" / TEXT).read_bytes() and "SHA3-256" in how
    with pytest.raises(ValueError, match="SHA3-256"):
        fetch.sqlite_dedication(data, "0" * 64)
    bad = _amalgamation(b"/*\n** no dedication here\n*************************\n*/\n")
    with pytest.raises(ValueError, match="no dedication"):
        fetch.sqlite_dedication(bad, hashlib.sha3_256(bad).hexdigest())


# ------------------------------------------------------------------------------------------------ the source offer's wording
def test_the_source_reference_no_longer_says_the_version_is_unread():
    ref = json.loads((ROOT / "packaging/source-offer/third-party-sources.json").read_text())["components"]["sqlite:sqlite3.dll"]
    assert ref["version"] == "3.49.1" and ref["purl"] == "pkg:generic/sqlite@3.49.1" and "source" not in ref
    assert "read from the shipped file's version resource" in ref["unresolved"] and "not read from it" not in ref["unresolved"]
