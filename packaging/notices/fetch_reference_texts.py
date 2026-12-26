#!/usr/bin/env python3
"""Fetch the reference licence texts that `texts/` holds beyond the first set, and record each in `texts/MANIFEST.json`.

  fetch_reference_texts.py            download every entry below, write texts/<name>, update MANIFEST.json
  fetch_reference_texts.py --only N   the same for the named entries only (repeatable)
  fetch_reference_texts.py --verify   offline: check every file named in MANIFEST.json against its recorded sha256

Each entry names the exact upstream tag or commit, so that the text is the one of the packaged (or declared) version
wherever such a version exists; where the text comes from a LATER commit than the packaged one (objc2) the description
says so. Presence of a text here is not a clearance. Standard library only. Network: raw.githubusercontent.com and, for the
Microsoft texts, Microsoft's own hosts (api.nuget.org packages published by Microsoft or the PSF, download.microsoft.com,
visualstudio.microsoft.com, developer.microsoft.com, learn.microsoft.com).

Most texts are stored as fetched. Where Microsoft publishes a text only inside a container (a NuGet package, an RTF or .docx
file, a JSON answer holding HTML), the entry names an extraction and the stored file is the text taken out of it, word for
word, by the functions below (no wording is added); MANIFEST.json then records the extraction and the sha256 of the fetched
bytes as well. Word's automatic list numbering (.docx) is not reproduced; RTF list labels are kept, they are text in the file.
"""
from __future__ import annotations

import argparse
import hashlib
import html.parser
import io
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEXTS = HERE / "texts"
UA = {"User-Agent": "redevops-notices/1 (licence texts for a source offer; contact: redevops.io)"}
RAW = "https://raw.githubusercontent.com"
OBJC2 = "8a5abacd90d5403fc0463459a35826f892b9142e"      # madsmtm/objc2 HEAD fetched 2026-11-04; first has the three texts
DUCK = "v1.5.5"                                          # duckdb/duckdb tag (commit d8cdaa33fda8df955cc76ef58a280f68f4cd43fa)
DUCK_THIRD_PARTY = ("brotli", "concurrentqueue", "fast_float", "fastpforlib", "fmt", "fsst", "httplib", "hyperloglog",
                    "jaro_winkler", "jemalloc", "libpg_query", "lz4", "mbedtls", "miniz", "parquet", "pcg", "pdqsort", "re2",
                    "ska_sort", "skiplist", "snappy", "snowball", "tdigest", "utf8proc", "vergesort", "yyjson", "zstd",
                    "thrift/thrift")

# name -> (url, description) or (url, description, extraction); extractions: see extract() below
ENTRIES: dict[str, tuple] = {
    "objc2-LICENSE-MIT.txt": (
        f"{RAW}/madsmtm/objc2/{OBJC2}/LICENSE-MIT.txt",
        "MIT text of the madsmtm/objc2 repository (Copyright 2026 Mads Marquart) from upstream commit 8a5abacd, which is LATER "
        "than the commits the packaged crates were built from (those hold only the licence-selection statement LICENSE.md); "
        "for objc2, block2, objc2-foundation, objc2-encode. UNVERIFIED that the copyright line applies to the packaged versions"),
    "objc2-LICENSE-ZLIB.txt": (
        f"{RAW}/madsmtm/objc2/{OBJC2}/LICENSE-ZLIB.txt",
        "Zlib text of the madsmtm/objc2 repository, upstream commit 8a5abacd (later than the packaged crates); for the "
        "'Zlib OR Apache-2.0 OR MIT' crates"),
    "objc2-LICENSE-APACHE.txt": (
        f"{RAW}/madsmtm/objc2/{OBJC2}/LICENSE-APACHE.txt",
        "Apache-2.0 text of the madsmtm/objc2 repository, upstream commit 8a5abacd (later than the packaged crates); for the "
        "'Zlib OR Apache-2.0 OR MIT' crates"),
    "libyaml-0.2.5-License.txt": (
        f"{RAW}/yaml/libyaml/0.2.5/License",
        "libyaml 0.2.5 License (MIT). PyYAML 6.0.3's CI builds its wheels against libyaml ref 0.2.5 "
        "(.github/workflows/ci.yaml LIBYAML_REF default); the version linked in the shipped _yaml extension was not read from "
        "the binary"),
    "libffi-3.4.4-LICENSE.txt": (
        f"{RAW}/libffi/libffi/v3.4.4/LICENSE",
        "libffi v3.4.4 LICENSE (MIT); byte-identical to python/cpython-source-deps tag libffi-3.4.4. CPython v3.12.10 "
        "PCbuild/get_externals.bat names libffi-3.4.4 as the Windows libffi; the version of libffi-8.dll actually shipped was "
        "not read from the file"),
    "NSIS-trunk-COPYING.txt": (
        "https://sourceforge.net/p/nsis/code/HEAD/tree/NSIS/trunk/COPYING?format=raw",
        "NSIS COPYING (HEAD of the NSIS trunk on 2026-11-04: zlib/libpng for the stub and plug-ins, bzip2 licence, Common Public "
        "License 1.0 for the LZMA module). tauri-bundler 2.10.4 downloads NSIS 3.13 and defaults to LZMA compression; the NSIS "
        "version and compression used for any installer are UNVERIFIED (no Windows build exists)"),
    "GCC-14.2.0-COPYING3.txt": (
        f"{RAW}/gcc-mirror/gcc/releases/gcc-14.2.0/COPYING3",
        'GNU GPL version 3 (COPYING3 of the GCC source tree, tag releases/gcc-14.2.0). The Linux sidecar carries libgcc_s.so.1 and libstdc++.so.6 copied from the build machine (Ubuntu 24.04: gcc-14 packages); the exact package is named in SOURCE-OFFER.md'),
    "GCC-14.2.0-COPYING.RUNTIME.txt": (
        f"{RAW}/gcc-mirror/gcc/releases/gcc-14.2.0/COPYING.RUNTIME",
        'GCC Runtime Library Exception 3.1 (COPYING.RUNTIME of the GCC source tree, tag releases/gcc-14.2.0), the exception under which libgcc and libstdc++ are published'),
    "WiX3-LICENSE.txt": (
        f"{RAW}/wixtoolset/wix3/wix3141rtm/LICENSE.TXT",
        "WiX Toolset v3 LICENSE.TXT (Microsoft Reciprocal License). tauri-bundler 2.10.4 downloads wix314-binaries.zip "
        "(wix3141rtm); which WiX-supplied files, if any, end up inside an MSI is UNVERIFIED (no Windows build exists)"),
    "bzip2-1.0.8-LICENSE.txt": (
        f"{RAW}/libarchive/bzip2/bzip2-1.0.8/LICENSE",
        "bzip2 1.0.8 LICENSE. A version banner '1.0.8, 13-Jul-2019' is present in the libpython3.12.dylib of the python-build-"
        "standalone 3.12.10 interpreter used by the local macOS candidate (OBSERVED by strings); the linkage in other interpreter builds "
        "is not established"),
    "Tcl-8.6.14-license.terms.txt": (
        f"{RAW}/tcltk/tcl/core-8-6-14/license.terms",
        "Tcl 8.6.14 license.terms. Tcl/Tk 8.6.14 version strings are present in the libpython3.12.dylib of the python-build-standalone "
        "interpreter used by the local candidate although tkinter is excluded from the sidecar archive (OBSERVED by strings)"),
    "Tk-8.6.14-license.terms.txt": (
        f"{RAW}/tcltk/tk/core-8-6-14/license.terms", "Tk 8.6.14 license.terms (see the Tcl entry)"),
    "expat-2.6.3-COPYING.txt": (
        f"{RAW}/libexpat/libexpat/R_2_6_3/expat/COPYING",
        "expat 2.6.3 COPYING (MIT). The banner 'expat_2.6.3' is present in the libpython3.12.dylib of the python-build-standalone "
        "interpreter used by the local candidate (OBSERVED by strings); CPython's Doc/license.rst also covers expat"),
    "duckdb-1.5.5-LICENSE.txt": (
        f"{RAW}/duckdb/duckdb/{DUCK}/LICENSE", "DuckDB LICENSE (MIT) at tag v1.5.5"),
}
for _d in DUCK_THIRD_PARTY:
    _n = _d.replace("/", "-")
    ENTRIES[f"duckdb-1.5.5-third_party-{_n}-LICENSE.txt"] = (
        f"{RAW}/duckdb/duckdb/{DUCK}/third_party/{_d}/LICENSE",
        f"DuckDB source tree tag v1.5.5, third_party/{_d}/LICENSE. The wheel statically embeds third-party libraries; which of "
        "this tree's libraries are linked into the shipped _duckdb extension was NOT established")
ENTRIES["duckdb-1.5.5-third_party-tdigest-NOTICES.txt"] = (
    f"{RAW}/duckdb/duckdb/{DUCK}/third_party/tdigest/NOTICES",
    "DuckDB source tree tag v1.5.5, third_party/tdigest/NOTICES (as above: linkage not established)")

# libappindicator-sys 0.9.0 (Linux launcher, tray icon): its crate package holds no licence file and its Cargo.toml names no
# repository, so fetch_crate_sources.py cannot find the upstream files by itself. The package's .cargo_vcs_info.json names commit
# eafd1e36 of tauri-apps/libappindicator-rs (path_in_vcs "sys"), which is the tag libappindicator-sys-v0.9.0.
LIBAPPINDICATOR = "eafd1e3682a1247f595410266091e9684021cb6f"
ENTRIES["libappindicator-rs-libappindicator-sys-v0.9.0-LICENSE-MIT.txt"] = (
    f"{RAW}/tauri-apps/libappindicator-rs/{LIBAPPINDICATOR}/LICENSE-MIT",
    "LICENSE-MIT at the root of tauri-apps/libappindicator-rs at commit eafd1e36 (tag libappindicator-sys-v0.9.0), the commit "
    "the crates.io package libappindicator-sys 0.9.0 was published from (its .cargo_vcs_info.json, path_in_vcs 'sys'). The package "
    "(sha256 6e9ec521..., equal to the crates.io index cksum and the Cargo.lock checksum) holds no licence file; its Cargo.toml.orig, "
    "src/lib.rs and CHANGELOG.md are byte-identical to sys/ at that commit (compared 2026-12-26). Not a file of the package")

# SQLite 3.49.1 (sqlite3.dll of CPython's Windows distribution, bundled into the Windows sidecar). SQLite is in the public domain and
# ships no licence file; the text is the authors' dedication at the top of sqlite3.h, taken word for word from the amalgamation
# sqlite3.c (which embeds sqlite3.h) of python/cpython-source-deps tag sqlite-3.49.1.0 (commit cb7a3997), the source CPython v3.12.10
# builds sqlite3.dll from (PCbuild/get_externals.bat). The extraction first checks the SHA3-256 of the fetched sqlite3.c against the
# value sqlite.org publishes for 3.49.1 (https://sqlite.org/releaselog/3_49_1.html).
SQLITE_DEPS = "cb7a3997059739fe9c63b2819aeda7c6907510ef"
SQLITE_C_SHA3 = "22eab05c842463a3705c63922f12f68531200185ced510ed6aed2065ca44e816"
ENTRIES["sqlite-3.49.1-dedication.txt"] = (
    f"{RAW}/python/cpython-source-deps/{SQLITE_DEPS}/sqlite3.c",
    "SQLite 3.49.1: the public-domain dedication at the top of sqlite3.h, word for word, as embedded in the amalgamation sqlite3.c of "
    "python/cpython-source-deps at commit cb7a3997 (tag sqlite-3.49.1.0), the source CPython v3.12.10 builds sqlite3.dll from "
    "(PCbuild/get_externals.bat). sqlite3.c's SHA3-256 equals the one sqlite.org publishes for 3.49.1 (releaselog/3_49_1.html); its "
    "SQLITE_SOURCE_ID 2025-02-18 13:38:58 873d4e27... is the one the shipped sqlite3.dll carries. Taken from the version's source, not "
    "from the shipped binary (which carries no notice text)",
    f"sqlite-dedication:{SQLITE_C_SHA3}")

# Microsoft parts of the Windows installers (sidecar runtime DLLs, the WebView2 loader linked into the launcher, the WebView2
# Runtime installer embedded by tauri-bundler's offlineInstaller mode). Versions: what native-packaging run 51438372691
# (windows-2022, 2026-12-23) shipped, read from the files' version resources and compared byte for byte where a Microsoft or
# PSF package of that version exists (see each description).
NUGET = "https://api.nuget.org/v3-flatcontainer"
ENTRIES.update({
    "Microsoft.Web.WebView2-1.0.3650.58-LICENSE.txt": (
        f"{NUGET}/microsoft.web.webview2/1.0.3650.58/microsoft.web.webview2.1.0.3650.58.nupkg",
        "LICENSE.txt of Microsoft's WebView2 SDK NuGet package Microsoft.Web.WebView2 1.0.3650.58 (its nuspec names it as the "
        "package licence). webview2-com-sys 0.38.2 statically links WebView2LoaderStatic.lib into the launcher on the MSVC target; "
        "its x64/WebView2LoaderStatic.lib is byte-identical to build/native/x64/WebView2LoaderStatic.lib of this package (sha256 "
        "0659b741..., compared 2026-12-23). The package's NOTICE.txt (Antlr3.Runtime, StringTemplate4) is not added: whether any "
        "of that code is in the static loader was not established",
        "zip:LICENSE.txt"),
    "Microsoft-Edge-WebView2-Runtime-license-terms-en-us.txt": (
        "https://developer.microsoft.com/microsoft-edge/api/eula/webview2?locale=en-us",
        "MICROSOFT SOFTWARE LICENSE TERMS - MICROSOFT EDGE WEBVIEW2 RUNTIME, as served on 2026-12-23 to the download dialog of "
        "the Evergreen Standalone Installer at https://developer.microsoft.com/microsoft-edge/webview2/ (field evergreenHtml of "
        "the JSON answer; the page offers the installer only after this text). The text carries no version or date. The "
        "installers embed MicrosoftEdgeWebView2RuntimeInstallerX64.exe (Microsoft Edge Update Setup 1.3.329.19, carrying "
        "WebView2 Runtime 159.0.4402.78 in run 51438372691); tauri-bundler downloads it at bundle time from a moving Microsoft "
        "link, so a later build can carry another version",
        "json-html:evergreenHtml"),
    "Microsoft-Windows-SDK-license-terms-WIN10SDK.txt": (
        "https://download.microsoft.com/download/0/F/F/0FF2B061-47DD-4F55-89B6-FD1D8C44F14D/sdk_license.rtf",
        "MICROSOFT SOFTWARE LICENSE TERMS - MICROSOFT WINDOWS SOFTWARE DEVELOPMENT KIT (SDK) FOR WINDOWS 10 (EULAID "
        "WIN10SDK.RTM.AUG_2018_en-US): the target of https://aka.ms/WinSDKLicenseURL, which the nuspec of Microsoft's NuGet "
        "package Microsoft.Windows.SDK.CPP 10.0.26100.1742 names as its licence. ucrtbase.dll and the 42 api-ms-win-*.dll in the "
        "sidecar are byte-identical to c/Redist/10.0.26100.0/ucrt/DLLs/x64 of that package (all 43 compared 2026-12-23). "
        "UNVERIFIED that the Windows SDK installed on the build image shows the same text",
        "rtf"),
    "Microsoft-Windows-SDK-redist-lists.txt": (
        "https://learn.microsoft.com/en-us/legal/windows-sdk/redist",
        "Windows SDK redist lists (the REDIST.TXT list that the Windows SDK licence's Distributable Code section points to via "
        "http://go.microsoft.com/fwlink/?LinkId=524842), page 'UPDATED 10/21/2024', updated_at 2026-12-03, as the Markdown "
        "learn.microsoft.com serves (stored unchanged: front matter, Markdown escapes such as \\_ and entities such as &lt; as served). It lists Redist\\ucrt\\DLLs\\x64\\ucrtbase.dll and 38 of the 42 api-ms-win-*.dll the sidecar "
        "ships; api-ms-win-core-fibers-l1-1-0, api-ms-win-core-fibers-l1-1-1, api-ms-win-core-kernel32-legacy-l1-1-1 and "
        "api-ms-win-core-sysinfo-l1-2-0 are NOT on it (they are in the SDK's ucrt redist folder)",
        "markdown"),
    "Microsoft-Visual-Studio-2022-Community-license-terms.txt": (
        "https://visualstudio.microsoft.com/wp-content/uploads/2026/07/Visual-Studio-2022-Community-License-EN-3-1.docx",
        "MICROSOFT SOFTWARE LICENSE TERMS - MICROSOFT VISUAL STUDIO COMMUNITY 2022 (EULAID VS_Comm_2022_ENU.1033), the document "
        "https://visualstudio.microsoft.com/license-terms/vs2022-ga-community/ embeds (fetched 2026-12-23); section DISTRIBUTABLE "
        "CODE points to the Distributable List https://aka.ms/vs/17/redistribution. One of the two VS 2022 licence texts: the "
        "edition under which the shipped VCRUNTIME140 copies were redistributed upstream is UNVERIFIED. Word's automatic "
        "numbering of sections and items is not text in the .docx and is not reproduced (the text calls DISTRIBUTABLE CODE "
        "'Section 4')",
        "docx"),
    "Microsoft-Visual-Studio-2022-Enterprise-Professional-license-terms.txt": (
        "https://visualstudio.microsoft.com/wp-content/uploads/2026/07/Visual-Studio-2022-Enterprise-Professional-License-EN-2-1.docx",
        "MICROSOFT SOFTWARE LICENSE TERMS - MICROSOFT VISUAL STUDIO ENTERPRISE 2022, VISUAL STUDIO PROFESSIONAL 2022, AND TRIAL "
        "EDITION (EULAID VS_EntPro_2022_ENU.1033), the document https://visualstudio.microsoft.com/license-terms/vs2022-ga-"
        "proenterprise/ embeds (fetched 2026-12-23); see the Community entry for why both are kept. Word's automatic "
        "numbering is not reproduced (the text calls DISTRIBUTABLE CODE 'Section 5')",
        "docx"),
    "Microsoft-Visual-Studio-2022-redistribution.txt": (
        "https://learn.microsoft.com/en-us/visualstudio/releases/2022/redistribution",
        "Distributable Code for Visual Studio 2022 (the Distributable List https://aka.ms/vs/17/redistribution redirects here), "
        "updated_at 2025-09-11, as the Markdown learn.microsoft.com served on 2026-12-23 (stored unchanged: front matter and "
        "Markdown escapes such as \\_ as served). Section 'Visual C++ Runtime Files' "
        "covers [VisualStudioFolder]\\VC\\redist; VCRUNTIME140.dll and VCRUNTIME140_1.dll 14.42.34438.0 are MSVC 14.42 "
        "(Visual Studio 2022 17.12) runtime files",
        "markdown"),
    "CPython-3.12.10-Windows-binary-LICENSE.txt": (
        f"{NUGET}/python/3.12.10/python.3.12.10.nupkg",
        "tools/LICENSE.txt of the PSF's NuGet package python 3.12.10 (the Windows binary build's LICENSE.txt, with the section "
        "'Additional Conditions for this Windows binary build' on Microsoft Distributable Code). VCRUNTIME140.dll and "
        "VCRUNTIME140_1.dll in the sidecar are byte-identical to tools/vcruntime140.dll and tools/vcruntime140_1.dll of this "
        "package (compared 2026-12-23); the build froze with actions/setup-python 3.12.10, the python.org Windows build",
        "zip:tools/LICENSE.txt"),
})


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def get(url: str, tries: int = 6, accept: str | None = None) -> bytes:
    import time
    headers = dict(UA, Accept=accept) if accept else UA
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                return r.read()
        except (OSError, TimeoutError):          # includes URLError / HTTPError; a 404 is retried too, then raised
            if attempt == tries - 1:
                raise
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


# ------------------------------------------------------------------ extractions (word for word, no wording added)

_BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "ul", "ol", "section", "article",
          "header", "footer", "td", "th", "dt", "dd", "blockquote", "pre", "hr"}


class _HTMLText(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self.skip += 1
        if tag in _BLOCK:
            self.out.append("\n")
        if tag == "li":
            self.out.append("- ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg"):
            self.skip = max(0, self.skip - 1)
        if tag in _BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(re.sub(r"\s+", " ", data))


def _tidy(text: str) -> str:
    text = "\n".join(line.strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def html_to_text(markup: str) -> str:
    p = _HTMLText()
    p.feed(markup)
    p.close()
    return _tidy("".join(p.out))


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_to_text(data: bytes) -> str:
    """The paragraph text of word/document.xml, one paragraph per line (Word's automatic list numbering is not text)."""
    root = ET.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    lines = []
    for p in root.iter(_W + "p"):
        parts = []
        for el in p.iter():
            if el.tag == _W + "t":
                parts.append(el.text or "")
            elif el.tag == _W + "tab":
                parts.append("\t")
            elif el.tag == _W + "noBreakHyphen":
                parts.append("\u2011")
            elif el.tag in (_W + "br", _W + "cr"):
                parts.append("\n")
        lines.append("".join(parts).rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


_RTF_SKIP = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "listtable", "listoverridetable", "rsidtbl", "generator",
             "xmlnstbl", "themedata", "colorschememapping", "latentstyles", "datastore", "mmathPr", "pgdsctbl", "revtbl",
             "filetbl", "object", "fldinst", "header", "headerl", "headerr", "headerf", "footer", "footerl", "footerr",
             "footerf", "defchp", "defpap", "wgrffmtfilter", "fchars", "lchars", "operator", "author", "title", "company",
             "pnseclvl"}
_RTF_CHARS = {"par": "\n", "line": "\n", "row": "\n", "sect": "\n", "page": "\n", "tab": "\t", "cell": "\t",
              "emdash": "\u2014", "endash": "\u2013", "lquote": "\u2018", "rquote": "\u2019", "ldblquote": "\u201c",
              "rdblquote": "\u201d", "bullet": "\u2022", "emspace": " ", "enspace": " ", "qmspace": " "}
_RTF_TOKEN = re.compile(rb"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|(\r\n|\r|\n)|([^\\{}\r\n]+)", re.S)


def rtf_to_text(data: bytes) -> str:
    """The visible text of an RTF document: destinations (font/colour/style tables, metadata, field codes) are skipped,
    \\uN and \\'hh (cp1252) are decoded, paragraph marks become line ends; list labels (\\listtext) are kept."""
    out: list[str] = []
    stack: list[tuple[bool, int]] = []
    skip, uc, pending = False, 1, 0
    for m in _RTF_TOKEN.finditer(data):
        word, arg, hexc, sym, brace, newline, txt = m.groups()
        if brace == b"{":
            stack.append((skip, uc))
            pending = 0
        elif brace == b"}":
            skip, uc = stack.pop() if stack else (False, 1)
            pending = 0
        elif newline:
            continue
        elif word is not None:
            w = word.decode()
            if pending and w != "u":
                pending -= 1
            elif w in _RTF_SKIP:
                skip = True
            elif w == "uc":
                uc = int(arg)
            elif w == "u" and not skip:
                n = int(arg)
                out.append(chr(n + 65536 if n < 0 else n))
                pending = uc
            elif w in _RTF_CHARS and not skip:
                out.append(_RTF_CHARS[w])
        elif hexc is not None:
            if pending:
                pending -= 1
            elif not skip:
                out.append(bytes([int(hexc, 16)]).decode("cp1252", errors="replace"))
        elif sym is not None:
            ch = sym.decode("latin-1")
            if ch == "*":
                skip = True
            elif not skip and ch in "\\{}":
                out.append(ch)
            elif not skip and ch == "~":
                out.append("\u00a0")
            elif not skip and ch == "_":
                out.append("\u2011")          # RTF's non-breaking hyphen
        elif txt is not None:
            if pending:
                k = min(pending, len(txt))
                txt, pending = txt[k:], pending - k
            if not skip and txt:
                out.append(txt.decode("cp1252", errors="replace"))
    lines = [line.rstrip() for line in "".join(out).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


SQLITE_H_BEGIN = b"/************** Begin file sqlite3.h *****************************************/\n"


def sqlite_dedication(data: bytes, sha3: str) -> tuple[bytes, str]:
    """The SQLite authors' dedication at the top of sqlite3.h, from an amalgamation sqlite3.c whose SHA3-256 is the one sqlite.org
    publishes for the release: the lines of the header's first comment from its opening '/*' to the line of asterisks that ends the
    dedication, unchanged (the description of the header that follows in the same comment is not part of it)."""
    got = hashlib.sha3_256(data).hexdigest()
    if got != sha3:
        raise ValueError(f"sqlite3.c SHA3-256 is {got}, sqlite.org publishes {sha3}")
    i = data.find(SQLITE_H_BEGIN)
    if i < 0:
        raise ValueError("no embedded sqlite3.h in the fetched sqlite3.c")
    lines = data[i + len(SQLITE_H_BEGIN):].split(b"\n")
    if lines[0] != b"/*":
        raise ValueError("the embedded sqlite3.h does not open with a comment")
    end = next((n for n, line in enumerate(lines[:20]) if re.fullmatch(rb"\*{20,}", line)), None)
    if end is None or b"disclaims copyright" not in b"\n".join(lines[:end]):
        raise ValueError("no dedication found at the top of the embedded sqlite3.h")
    text = b"\n".join(lines[:end + 1]) + b"\n"
    return text, (f"the dedication at the top of the sqlite3.h embedded in the fetched sqlite3.c (lines '/*' to the line of asterisks after "
                  f"the blessing), unchanged; the fetched sqlite3.c has SHA3-256 {sha3}, the value sqlite.org publishes for the release")


def extract(spec: str | None, data: bytes) -> tuple[bytes, str]:
    """(stored bytes, how they were obtained) for an ENTRIES extraction spec."""
    if spec is None:
        return data, ""
    if spec == "markdown":
        if data.lstrip()[:1] == b"<":
            raise ValueError("asked for Markdown, the server sent HTML")
        return data, ""
    if spec.startswith("zip:"):
        member = spec[4:]
        return zipfile.ZipFile(io.BytesIO(data)).read(member), f"member {member} of the fetched package (zip), unchanged"
    if spec.startswith("json-html:"):
        field = spec[len("json-html:"):]
        text = html_to_text(json.loads(data.decode("utf-8"))[field])
        return text.encode("utf-8"), f"text of the HTML in field {field} of the fetched JSON (tags removed, whitespace collapsed)"
    if spec == "docx":
        return docx_to_text(data).encode("utf-8"), "paragraph text of word/document.xml of the fetched .docx"
    if spec == "rtf":
        return rtf_to_text(data).encode("utf-8"), "visible text of the fetched RTF (control words removed)"
    if spec.startswith("sqlite-dedication:"):
        return sqlite_dedication(data, spec.split(":", 1)[1])
    raise ValueError(f"unknown extraction {spec!r}")


def verify() -> int:
    man = json.loads((TEXTS / "MANIFEST.json").read_text(encoding="utf-8"))["files"]
    bad = 0
    for name, meta in sorted(man.items()):
        p = TEXTS / name
        if not p.is_file():
            print(f"MISSING {name}", file=sys.stderr); bad += 1
        elif sha256(p.read_bytes()) != meta["sha256"]:
            print(f"HASH MISMATCH {name}", file=sys.stderr); bad += 1
    print(f"{len(man)} manifest entries checked, {bad} problem(s)")
    return 1 if bad else 0


def fetch(only: list[str] | None = None) -> int:
    mpath = TEXTS / "MANIFEST.json"
    man = json.loads(mpath.read_text(encoding="utf-8"))
    unknown = sorted(set(only or []) - set(ENTRIES))
    if unknown:
        print(f"not an entry: {', '.join(unknown)}", file=sys.stderr)
        return 2
    for name, (url, desc, *rest) in ENTRIES.items():
        if only and name not in only:
            continue
        spec = rest[0] if rest else None
        fetched = get(url, accept="text/markdown" if spec == "markdown" else None)
        data, how = extract(spec, fetched)
        if not data.strip():
            print(f"EMPTY {url}", file=sys.stderr)
            return 1
        (TEXTS / name).write_bytes(data)
        man["files"][name] = {"source": url, "description": desc, "sha256": sha256(data), "bytes": len(data)}
        if how:
            man["files"][name].update({"extracted": how, "source_sha256": sha256(fetched)})
        print(f"{name}  {len(data)} bytes  {sha256(data)[:16]}")
    man["files"] = dict(sorted(man["files"].items()))
    mpath.write_text(json.dumps(man, indent=2) + "\n", encoding="utf-8")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--only", action="append", metavar="NAME", help="fetch only this entry (repeatable)")
    a = ap.parse_args(argv)
    return verify() if a.verify else fetch(a.only)


if __name__ == "__main__":
    sys.exit(main())
