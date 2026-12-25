"""Windows notices: the Microsoft parts the installers ship get Microsoft's own texts (no wording of ours).

* the sidecar's VCRUNTIME140(_1).dll, ucrtbase.dll and api-ms-win-* forwarders, the WebView2 Runtime installer that
  offlineInstaller embeds, and the WebView2 loader webview2-com-sys links statically resolve to texts by the SBOM's keys;
* every new text is recorded in texts/MANIFEST.json with its source and, where it was taken out of a container, the
  extraction and the sha256 of the fetched bytes;
* the extractions (zip member, HTML in JSON, .docx, RTF) reproduce the words of the source and add none;
* the entry for webview2-com-sys follows the locked crate version (a bump must revisit the WebView2 SDK version);
* the DLL entries carry for_versions: another shipped version is reported missing instead of reusing stale evidence.
"""
from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NOTICES = ROOT / "packaging" / "notices"
TEXTS = NOTICES / "texts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_notices_ms_{name}", NOTICES / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


gen = _load("generate_notices")
fetch = _load("fetch_reference_texts")
COMPONENTS = json.loads((NOTICES / "components.json").read_text(encoding="utf-8"))
MANIFEST = json.loads((TEXTS / "MANIFEST.json").read_text(encoding="utf-8"))["files"]

MS_TEXTS = {
    "Microsoft.Web.WebView2-1.0.3650.58-LICENSE.txt": "Copyright (C) Microsoft Corporation. All rights reserved.",
    "Microsoft-Edge-WebView2-Runtime-license-terms-en-us.txt": "MICROSOFT EDGE WEBVIEW2 RUNTIME",
    "Microsoft-Windows-SDK-license-terms-WIN10SDK.txt": "EULAID:WIN10SDK.RTM.AUG_2018_en-US",
    "Microsoft-Windows-SDK-redist-lists.txt": "Redist\\ucrt\\DLLs\\x64\\ucrtbase.dll",
    "Microsoft-Visual-Studio-2022-Community-license-terms.txt": "EULAID: VS_Comm_2022_ENU.1033",
    "Microsoft-Visual-Studio-2022-Enterprise-Professional-license-terms.txt": "EULAID: VS_EntPro_2022_ENU.1033",
    "Microsoft-Visual-Studio-2022-redistribution.txt": "### Visual C++ Runtime Files",
    "CPython-3.12.10-Windows-binary-LICENSE.txt": "Additional Conditions for this Windows binary build",
}


def _prop(key: str) -> list[dict]:
    return [{"name": "redevops:key", "value": key}]


def _windows_sbom(tmp: Path) -> Path:
    """The Microsoft components exactly as packaging/sbom writes them for the Windows build (run 51438372691)."""
    comps = [
        {"type": "library", "name": "ucrtbase.dll", "version": "10.0.26100.1742",
         "purl": "pkg:generic/microsoft-ucrtbase@10.0.26100.1742", "properties": _prop("ms-dll:ucrtbase.dll")},
        {"type": "library", "name": "VCRUNTIME140.dll", "version": "14.42.34438.0",
         "purl": "pkg:generic/microsoft-vcruntime140@14.42.34438.0", "properties": _prop("ms-dll:vcruntime140.dll")},
        {"type": "library", "name": "VCRUNTIME140_1.dll", "version": "14.42.34438.0",
         "purl": "pkg:generic/microsoft-vcruntime140_1@14.42.34438.0", "properties": _prop("ms-dll:vcruntime140_1.dll")},
        {"type": "library", "name": "Windows Universal CRT API-set forwarders (api-ms-win-*.dll)", "version": "10.0.26100.1742",
         "properties": _prop("ms-apiset")},
        {"type": "platform", "name": "Microsoft Edge WebView2 Runtime", "scope": "excluded", "properties": _prop("platform:webview2")},
        {"type": "library", "name": "webview2-com-sys", "version": "0.38.2", "purl": "pkg:cargo/webview2-com-sys@0.38.2",
         "licenses": [{"expression": "MIT"}], "properties": _prop("cargo:webview2-com-sys@0.38.2")},
    ]
    p = tmp / "sbom.json"
    p.write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.5", "components": comps}))
    return p


def test_the_microsoft_components_of_the_windows_build_get_microsofts_texts(tmp_path):
    crates = tmp_path / "crates"
    (crates / "webview2-com-sys-0.38.2").mkdir(parents=True)
    (crates / "webview2-com-sys-0.38.2" / "LICENSE").write_text("MIT License\n\nCopyright (c) the webview2-rs authors\n")
    out = tmp_path / "out"
    records, missing = gen.run(_windows_sbom(tmp_path), [], [crates], TEXTS, NOTICES / "components.json", out, "t", [],
                               platform="windows")
    assert missing == [], [(m["name"], m["reasons"]) for m in missing]
    by = {r["name"]: r for r in records}
    labels = lambda n: [f["label"] for f in by[n]["files"]]
    vc = ["texts/Microsoft-Visual-Studio-2022-Community-license-terms.txt",
          "texts/Microsoft-Visual-Studio-2022-Enterprise-Professional-license-terms.txt",
          "texts/Microsoft-Visual-Studio-2022-redistribution.txt", "texts/CPython-3.12.10-Windows-binary-LICENSE.txt"]
    sdk = ["texts/Microsoft-Windows-SDK-license-terms-WIN10SDK.txt", "texts/Microsoft-Windows-SDK-redist-lists.txt"]
    assert labels("VCRUNTIME140.dll") == vc and labels("VCRUNTIME140_1.dll") == vc
    assert labels("ucrtbase.dll") == sdk and labels("Windows Universal CRT API-set forwarders (api-ms-win-*.dll)") == sdk
    assert labels("Microsoft Edge WebView2 Runtime") == ["texts/Microsoft-Edge-WebView2-Runtime-license-terms-en-us.txt"]
    assert labels("webview2-com-sys") == ["texts/Microsoft.Web.WebView2-1.0.3650.58-LICENSE.txt", "webview2-com-sys-0.38.2/LICENSE"]
    for r in records:
        assert r["status"] == "text-found" and r["unverified"], r["name"]       # each says what is not established
    txt = (out / "THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
    for marker in MS_TEXTS.values():
        assert marker in txt, marker
    assert "** TEXT NOT FOUND **" not in txt and "\nTEXT NOT FOUND:" not in txt
    assert "pins-08" in txt                                                     # the governing-terms question stays open


def test_the_dead_webview2_key_is_gone_and_the_entries_name_versions_and_evidence():
    e = COMPONENTS["entries"]
    assert "key:platform:webview2-standalone" not in e          # the SBOM never emitted it, so it never printed
    assert "159.0.4402.78" in e["key:platform:webview2"]["note"] and "offlineInstaller" in e["key:platform:webview2"]["note"]
    # no paraphrase of Microsoft's obligations in our own words: the note points to the sections of the quoted text
    assert "must" not in e["key:platform:webview2"]["note"] and "section 9" in e["key:platform:webview2"]["note"]
    assert "SmartScreen" in e["key:platform:webview2"]["unverified"]
    for k in ("key:ms-dll:vcruntime140.dll", "key:ms-dll:vcruntime140_1.dll"):
        assert "14.42.34438.0" in e[k]["note"] and "python 3.12.10" in e[k]["note"], k
    for k in ("key:ms-dll:ucrtbase.dll", "key:ms-apiset"):
        assert "10.0.26100.1742" in e[k]["note"] and "Microsoft.Windows.SDK.CPP" in e[k]["note"], k
    for f in ("fibers-l1-1-0", "fibers-l1-1-1", "kernel32-legacy-l1-1-1", "sysinfo-l1-2-0"):
        assert f"api-ms-win-core-{f}" in e["key:ms-apiset"]["note"]
        assert f"api-ms-win-core-{f}.dll" not in (TEXTS / "Microsoft-Windows-SDK-redist-lists.txt").read_text(encoding="utf-8")
    static = {s["name"]: s for s in COMPONENTS["static_components"]}
    assert static["microsoft-vc-runtime"]["unverified"].startswith("SUPERSEDED")


def test_webview2_com_sys_entry_follows_the_locked_crate_version():
    lock = (ROOT / "deploy" / "launcher" / "src-tauri" / "Cargo.lock").read_text(encoding="utf-8")
    versions = re.findall(r'\[\[package\]\]\nname = "webview2-com-sys"\nversion = "([^"]+)"', lock)
    assert versions, "webview2-com-sys is no longer in the launcher's Cargo.lock"
    keys = {k for k in COMPONENTS["entries"] if k.startswith("cargo:webview2-com-sys@")}
    assert keys == {f"cargo:webview2-com-sys@{v}" for v in versions}, \
        "webview2-com-sys changed: check which WebView2 SDK its WebView2LoaderStatic.lib comes from and update the entry and text"


def test_every_microsoft_text_is_in_the_manifest_with_its_source_and_extraction():
    for name, marker in MS_TEXTS.items():
        meta = MANIFEST[name]
        assert name in fetch.ENTRIES and meta["source"] == fetch.ENTRIES[name][0], name
        assert marker in (TEXTS / name).read_text(encoding="utf-8"), name
        spec = fetch.ENTRIES[name][2]
        if spec == "markdown":
            assert "extracted" not in meta, name                     # stored as served
        else:
            assert meta["extracted"] and len(meta["source_sha256"]) == 64, name


def test_extractions_keep_the_words_and_add_none():
    # zip member, unchanged
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("LICENSE.txt", b"Copyright (C) Example.\r\n")
        z.writestr("other.txt", b"x")
    data, how = fetch.extract("zip:LICENSE.txt", buf.getvalue())
    assert data == b"Copyright (C) Example.\r\n" and "unchanged" in how
    # HTML inside JSON
    doc = json.dumps({"evergreenHtml": "<div><p><b>1.</b>  TERMS\n\t of use.</p><script>x()</script><ul><li>one</li></ul></div>"})
    data, _ = fetch.extract("json-html:evergreenHtml", doc.encode())
    assert data.decode() == "1. TERMS of use.\n\n- one\n"
    # .docx paragraphs (no numbering is invented)
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    xml = (f'<w:document xmlns:w="{w}"><w:body><w:p><w:r><w:t>DISTRIBUTABLE </w:t></w:r><w:r><w:t>CODE.</w:t></w:r></w:p>'
           f'<w:p><w:r><w:tab/><w:t>a. item</w:t></w:r></w:p></w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", xml)
    data, _ = fetch.extract("docx", buf.getvalue())
    assert data.decode() == "DISTRIBUTABLE CODE.\n\ta. item\n"
    # RTF: tables and field codes skipped, \uN / \'hh decoded, list labels kept
    rtf = (rb"{\rtf1\ansi\uc1{\fonttbl{\f0 Times;}}{\*\generator Word;}{\info{\title T}}"
           rb"{\listtext 1.\tab}TERMS \u8220?quoted\u8221? caf\'e9\par"
           rb"{\field{\*\fldinst HYPERLINK x}{\fldrslt link}}\par\emdash  end}")
    assert fetch.rtf_to_text(rtf) == "1.\tTERMS \u201cquoted\u201d caf\u00e9\nlink\n\u2014 end\n"


def test_fetch_only_refuses_an_unknown_name_without_network(monkeypatch):
    monkeypatch.setattr(fetch, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")))
    assert fetch.main(["--only", "no-such-text.txt"]) == 2


def test_a_dll_of_another_version_is_reported_missing_not_given_the_old_evidence(tmp_path):
    sb = tmp_path / "s.json"
    sb.write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.5", "components": [
        {"type": "library", "name": "ucrtbase.dll", "version": "10.0.26100.9999",
         "purl": "pkg:generic/microsoft-ucrtbase@10.0.26100.9999", "properties": _prop("ms-dll:ucrtbase.dll")},
        {"type": "library", "name": "VCRUNTIME140.dll", "version": "14.42.34438.0",
         "purl": "pkg:generic/microsoft-vcruntime140@14.42.34438.0", "properties": _prop("ms-dll:vcruntime140.dll")}]}))
    records, missing = gen.run(sb, [], [], TEXTS, NOTICES / "components.json", tmp_path / "o", "t", [])
    assert [m["name"] for m in missing] == ["ucrtbase.dll"]
    assert missing[0]["files"] == [] and missing[0]["decision"] == "D-LIC-6"
    assert "written for version 10.0.26100.1742; this build ships 10.0.26100.9999" in missing[0]["reasons"][0]
    assert {r["name"]: r["status"] for r in records}["VCRUNTIME140.dll"] == "text-found"


def test_fetch_only_rewrites_just_the_named_entries(tmp_path, monkeypatch):
    texts = tmp_path / "texts"
    texts.mkdir()
    (texts / "MANIFEST.json").write_text(json.dumps({"schema": 1, "files": {"keep.txt": {"sha256": "k"}}}))
    rtf = rb"{\rtf1\ansi{\fonttbl{\f0 T;}}LICENSE TERMS\par}"
    calls = []

    def fake_get(url, tries=6, accept=None):
        calls.append((url, accept))
        return rtf
    monkeypatch.setattr(fetch, "TEXTS", texts)
    monkeypatch.setattr(fetch, "get", fake_get)
    assert fetch.main(["--only", "Microsoft-Windows-SDK-license-terms-WIN10SDK.txt"]) == 0
    assert calls == [(fetch.ENTRIES["Microsoft-Windows-SDK-license-terms-WIN10SDK.txt"][0], None)]
    man = json.loads((texts / "MANIFEST.json").read_text())["files"]
    assert set(man) == {"keep.txt", "Microsoft-Windows-SDK-license-terms-WIN10SDK.txt"} and man["keep.txt"] == {"sha256": "k"}
    rec = man["Microsoft-Windows-SDK-license-terms-WIN10SDK.txt"]
    assert (texts / "Microsoft-Windows-SDK-license-terms-WIN10SDK.txt").read_bytes() == b"LICENSE TERMS\n"
    assert rec["extracted"].startswith("visible text of the fetched RTF") and rec["source_sha256"] == fetch.sha256(rtf)


def test_a_markdown_entry_refuses_an_html_answer():
    import pytest
    with pytest.raises(ValueError):
        fetch.extract("markdown", b"<!DOCTYPE html><html>...</html>")
    assert fetch.extract("markdown", b"---\ntitle: x\n---\n# T\n") == (b"---\ntitle: x\n---\n# T\n", "")
