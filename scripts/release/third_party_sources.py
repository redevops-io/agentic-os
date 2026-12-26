#!/usr/bin/env python3
"""Exact-version third-party sources, checked before an installer is distributed (owner decision 2026-12-25: exact-source availability is a mandatory
pre-publication check, so nothing is published first and backfilled later). Standard library only.

Every third-party component an installer's SOURCE-OFFER.md names (section 2: PyPI, npm, crates.io, runtime tarballs, Ubuntu source packages; section
3: parts the installer tools add) must have its source available at the exact version named, at the address the offer gives or at the registry's
own source address for that exact version:

  pypi     the offered files.pythonhosted.org sdist; PyPI's JSON API for that project and version must list that file, with the offered sha256
  crate    the crates.io .crate of that name and version: the sparse index (index.crates.io) must list the version with the offered checksum, and
           static.crates.io must serve the .crate (the offered crates.io API download address redirects there)
  npm      the registry's own tarball address for that name and version, which the offer must give; the registry's record of that version must
           name it, with the offered integrity (or sha1)
  ubuntu   the offered launchpad.net/ubuntu/+source/<source>/<version>: the archive must publish that exact source version, and serve every file of it
  generic  any other https address whose file name carries the whole version: the offer must give a sha256 or integrity value, and the bytes
           are downloaded and hashed
A component section 4 names without a source, an address that does not carry the row's exact version, a file the registry does not publish, a
row whose address is of another project, a digest that differs or is not one the check can read (only an explicit "not recorded" is
accepted in its place), or an address that is not served refuses: no newer or older version is ever substituted. Section 4 statements other than
the ones about the AppImage and snap inventories (which their own gates check) refuse too, so nothing shipped escapes by being written as prose.

Every request is anonymous (no credentials, no token), bounded (timeouts, retries with backoff on 429/5xx/network errors, a concurrency cap) and
recorded: the JSON report lists each component, each address asked, the HTTP status, and the registry's digest next to the offered one.

Owner rulings 2026-12-26:
  * host exact copies: a copyleft or source-obligation component (COPYLEFT) must also name, in the offer's section-2 table "Exact source copies
    hosted with this version", the hosted file(s) and digest(s) of its exact source, which must be the verified upstream file's (an Ubuntu source
    package: every file the archive publishes for that version); with --hosted-dir / --release-json (the gates: the release's assets or the files
    staged for it) each must also be there by sha256. A copyleft row without its copy refuses; upstream_only in the report lists any left.
  * Microsoft runtime / WebView2 rows (reason vendor-binary-only) are proprietary redistributables: accepted (result proprietary-redistributable)
    only with an exact version and their notice in THIRD_PARTY_NOTICES.txt of every installer naming them (--notices); otherwise they refuse.

    third_party_sources.py check --offer SOURCE-OFFER.md [--offer ...] [--notices THIRD_PARTY_NOTICES.txt ...] [--hosted-dir DIR | --release-json R]
                                 --report report.json [--workers 8]
"""
from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SCHEMA = "redevops.third-party-sources/1"
USER_AGENT = "agentic-os-source-gate (+https://github.com/redevops-io/agentic-os)"
# the same expression as packaging/sbom/generate_source_offer.py (which names the hosted copies); a test keeps them equal
COPYLEFT = re.compile(r"\b(?:AGPL|LGPL|GPL|MPL|EPL|CPL|CDDL|MS-RL|EUPL|OSL)|Commons[- ]Clause|General Public License|Mozilla Public|Eclipse Public|Common Public", re.I)
#: where a copy hosted by this project would live (a release asset of one of its repositories)
OWN_HOSTED = re.compile(r"https://github\.com/redevops-io/[A-Za-z0-9_.-]+/releases/download/")
SHA256 = re.compile(r"[0-9a-f]{64}")
SHA1 = re.compile(r"[0-9a-f]{40}")
#: what the generator writes in the digest column when it has none to give; anything else must be a digest the check can compare
NO_DIGEST = re.compile(r"(?:not recorded|no checksum recorded in the SBOM|Ubuntu source package \S+ \S+;.*)", re.S)
INTEGRITY = re.compile(r"sha(?:256|384|512)-[A-Za-z0-9+/=]+")
SECTION2 = "## 2."
TP_HEADER = ["component", "version", "declared licence", "source", "sha256 / integrity"]
INSTALLER_HEADER = ["component", "version", "declared licence", "in", "source", "sha256", "evidence"]
#: the section 3 table of offers generated before it had a sha256 column: read, so an older offer's rows are each checked (and refused for
#: giving no digest) instead of the table being skipped
INSTALLER_HEADER_V1 = ["component", "version", "declared licence", "in", "source", "evidence"]
#: section 4, a generated row of a component that ships with no source named: "- <name> <version|(version unknown)> (<licence>): <why>"
NO_SOURCE_ROW = re.compile(r"^- (?P<name>.+?) (?P<version>\(version unknown\)|\S+) \((?P<licence>.*?)\): (?P<why>.*)$")   # shape only; see _no_source_row
#: section 4 statements that name no single component but a set another gate already checks file by file (the AppImage and snap inventories,
#: source_gate.bundle_problems / snap_sources_published); any other bullet there is a problem, so nothing shipped escapes by being prose
INVENTORY_STATEMENTS = (
    "- Operating-system libraries that the AppImage bundler copies from the build machine into the AppImage",
    "- The AppImage runtime that the AppImage tools put in front of the AppImage",
    "- The Ubuntu packages that the Snap package stages",
)
LIMIT_ROW = re.compile(r"^- (L-[A-Z0-9-]+): (.*)$")
#: why a component has no source. Each refuses; the reason is a stable code in the report so that an owner ruling about one class (the Microsoft
#: runtime and WebView2 rows are proprietary redistributables, owner ruling 2026-12-26: ACCEPTED_AS) is applied as data without re-reading text.
#: The patterns are the generator's own wording: packaging/tools/collect_source_refs.py (ms-* keys) and installer-components.json (WebView2).
VENDOR_BINARY_ONLY = re.compile(r"^(?:Microsoft redistributable runtime: binary-only; no source is published by this project\b"
                                r"|Microsoft proprietary redistributable, distributed under Microsoft's redistribution terms\b)")    # a row's "why"
#: ... and only for the components it is written for (packaging/sbom/analyze.py ms-dll / ms-apiset): the wording alone does not class a row
VENDOR_NAMES = re.compile(r"(?:(?:vcruntime|msvcp|concrt|vccorlib)\d+(?:_\d+)?\.dll|ucrtbase\.dll|Windows Universal CRT API-set forwarders \(api-ms-win-\*\.dll\))",
                          re.I)
VENDOR_STATEMENT = re.compile(r"^- (?P<name>Microsoft Edge WebView2 Runtime standalone installer)(?: (?P<version>\d+(?:\.\d+)+))? \(embedded in the "
                              r"\.exe and the \.msi\): Microsoft (?:software distributed as a binary; no source is published by this project\."
                              r"|proprietary redistributable, distributed under Microsoft's redistribution terms\b.*)$")             # a whole bullet
#: owner ruling 2026-12-26: a vendor-binary-only row is a PROPRIETARY REDISTRIBUTABLE (Microsoft's redistribution terms, no source obligation) and is
#: accepted, as data through its reason code, only when it names an exact version and the installer's THIRD_PARTY_NOTICES.txt carries its notice
#: (an index line "[NNN] <name> <version> - ..."); otherwise it still refuses
ACCEPTED_AS = {"vendor-binary-only": "proprietary-redistributable"}
EXACT_VERSION = re.compile(r"\d+(?:\.\d+)+")
#: section 2 of an offer names, for every copyleft component, the exact source copy this project hosts on the version's GitHub Release
#: (owner ruling 2026-12-26: host exact copies); its rows are matched to the components by name and version
HOSTED_HEADING = re.compile(r"### Exact source copies hosted with this version \((\d+)\)")
HOSTED_HEADER = ["component", "version", "licence", "hosted file", "sha256 / integrity"]
REASONS = {
    "vendor-binary-only": "a vendor's binary-only redistributable, for which the vendor publishes no source (a proprietary redistributable: "
                          "accepted only with its exact version and its notice)",
    "no-source": "shipped with no source named",
    "version-unknown": "shipped without a version, so no exact-version source can be named",
}
TIMEOUT = 60
DOWNLOAD_TIMEOUT = 900
MAX_DOWNLOAD = 1 << 30
RETRIES = 3
MAX_WORKERS = 16
#: the whole check stops starting new components after this many seconds (each one then refuses); the jobs that run it time out at 30-60 min
DEADLINE = 20 * 60


class NotServed(Exception):
    def __init__(self, url: str, status: int | None, why: str = ""):
        super().__init__(f"{url}: {status or why}")
        self.url, self.status, self.why = url, status, why


# ── reading the offer ───────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _cells(line: str) -> list[str]:
    body = line.strip()
    if not (body.startswith("|") and body.endswith("|")):
        return []
    parts, cur, i = [], "", 1
    while i < len(body) - 1:
        if body[i] == "\\" and body[i + 1] == "|":
            cur, i = cur + "|", i + 2
            continue
        if body[i] == "|":
            parts.append(cur.strip())
            cur = ""
        else:
            cur += body[i]
        i += 1
    parts.append(cur.strip())
    return parts


def _no_source_row(line: str) -> dict | None:
    """A generated section 4 row, "- <name> <version|(version unknown)> (<licence>): <why>", read from its end: the licence is the balanced
    parenthesis that closes right before the first "): ", the version the last word before it. A name may hold spaces and parentheses
    ("Windows Universal CRT API-set forwarders (api-ms-win-*.dll)"), a licence parentheses ("Public domain (declared by the SQLite project)")."""
    if not NO_SOURCE_ROW.match(line):
        return None
    at = line.find("): ")
    while at != -1:
        depth, i = 0, at
        while i >= 2:
            depth += {")": 1, "(": -1}.get(line[i], 0)
            if depth == 0:
                break
            i -= 1
        head = line[2:i].rstrip() if depth == 0 and line[i - 1:i] == " " else ""
        if head.endswith(" (version unknown)"):
            name, version = head[: -len(" (version unknown)")], "(version unknown)"
        else:
            name, _, version = head.rpartition(" ")
        if name and version:
            return {"name": name, "version": version, "licence": line[i + 1:at], "why": line[at + 3:]}
        at = line.find("): ", at + 1)
    return None


def parse_offer(text: str) -> tuple[list[dict], list[str], list[dict]]:
    """(components, problems, limits) of one SOURCE-OFFER.md. A table row that does not have the table's columns, a group whose heading count is
    not its number of rows, or a missing section 2 is a problem: every component is checked, so none may slip past by its formatting."""
    comps, probs, limits = [], [], []
    section, group, want, header = "", "", None, None
    counts: dict[str, int] = {}

    def close_group():
        if group and want is not None and counts.get(group, 0) != want:
            probs.append(f"section 2 group {group!r}: its heading says {want} components, the table has {counts.get(group, 0)} rows")

    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("## "):
            close_group()
            section, group, want, header = line, "", None, None
            continue
        if section.startswith(SECTION2) and line.startswith("### "):
            close_group()
            if (hm := HOSTED_HEADING.fullmatch(line)):
                group, want, header = "hosted", int(hm.group(1)), None
                continue
            m = re.fullmatch(r"### (.+) \((\d+)\)", line)
            group, want, header = (m.group(1), int(m.group(2)), None) if m else (line[4:], None, None)
            if not m:
                probs.append(f"section 2 heading {line!r} does not give its number of components")
            continue
        cells = _cells(line)
        if section.startswith(SECTION2) and cells and group == "hosted":
            if header is None:
                if cells != HOSTED_HEADER:
                    probs.append(f"section 2 hosted copies: unexpected table header {cells}")
                header = cells
                continue
            if all(set(c) <= set("-: ") for c in cells):
                continue
            if header != HOSTED_HEADER or len(cells) != len(HOSTED_HEADER):
                probs.append(f"section 2 hosted copies: a row that cannot be read: {line[:120]}")
                continue
            counts[group] = counts.get(group, 0) + 1
            comps.append({"section": "hosted", "group": group, "name": cells[0], "version": cells[1], "licence": cells[2], "file": cells[3],
                          "digest": cells[4]})
        elif section.startswith(SECTION2) and cells:
            if header is None:
                if cells != TP_HEADER:
                    probs.append(f"section 2 group {group!r}: unexpected table header {cells}")
                header = cells
                continue
            if all(set(c) <= set("-: ") for c in cells):
                continue
            if len(cells) != len(TP_HEADER):
                probs.append(f"section 2 group {group!r}: a row with {len(cells)} columns: {line[:120]}")
                continue
            counts[group] = counts.get(group, 0) + 1
            comps.append({"section": 2, "group": group, "name": cells[0], "version": cells[1], "licence": cells[2], "url": cells[3], "digest": cells[4]})
        elif section.startswith("## 3.") and cells:
            if header is None:
                header = cells
                if cells not in (INSTALLER_HEADER, INSTALLER_HEADER_V1):
                    probs.append(f"section 3: unexpected table header {cells}")
                continue
            if all(set(c) <= set("-: ") for c in cells):
                continue
            if header not in (INSTALLER_HEADER, INSTALLER_HEADER_V1):
                probs.append(f"section 3: a row under an unexpected table header is not read: {line[:120]}")
                continue
            if len(cells) != len(header):
                probs.append(f"section 3: a row with {len(cells)} columns: {line[:120]}")
                continue
            comps.append({"section": 3, "group": f"installer tools ({cells[3]})", "name": cells[0], "version": cells[1], "licence": cells[2],
                          "url": cells[4], "digest": cells[5] if header == INSTALLER_HEADER else ""})
        elif section.startswith("## 4.") and line.startswith("- "):
            if (lm := LIMIT_ROW.match(line)):
                limits.append({"id": lm.group(1), "text": lm.group(2)})
            elif line.startswith(INVENTORY_STATEMENTS):
                continue
            elif (v := VENDOR_STATEMENT.match(line)):
                comps.append({"section": 4, "group": "no source named", "name": v.group("name"), "version": v.group("version") or "", "licence": "",
                              "url": "", "digest": "", "why": line[2:], "reason": "vendor-binary-only"})
            elif (m := _no_source_row(line)):
                reason = ("vendor-binary-only" if VENDOR_BINARY_ONLY.match(m["why"]) and VENDOR_NAMES.fullmatch(m["name"]) else
                          "version-unknown" if m["version"] == "(version unknown)" else "no-source")
                comps.append({"section": 4, "group": "no source named", **m, "url": "", "digest": "", "reason": reason})
            else:
                comps.append({"section": 4, "group": "no source named", "name": line[2:80], "version": "", "licence": "", "url": "", "digest": "",
                              "why": "a statement of something shipped without a source that no other gate checks", "reason": "no-source"})
    close_group()
    if SECTION2 not in text:
        probs.append("the source offer has no section 2 (third-party components): its third-party sources cannot be checked")
    elif not any(c["section"] == 2 for c in comps):
        probs.append("section 2 of the source offer lists no component: a build ships third-party code, so an empty list is not believed")
    return comps, probs, limits


# ── classifying an address ──────────────────────────────────────────────────────────────────────────────────────────────────────────

SDIST = re.compile(r"(?P<project>.+)-(?P<version>[^-]+?)\.(?:tar\.gz|tar\.bz2|tar\.xz|zip|tgz)")
PYPI_URL = re.compile(r"https://files\.pythonhosted\.org/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/(?P<file>[^/?#]+)")
CRATE_API = re.compile(r"https://crates\.io/api/v1/crates/(?P<name>[A-Za-z0-9_-]+)/(?P<version>[^/]+)/download")
CRATE_STATIC = re.compile(r"https://static\.crates\.io/crates/(?P<name>[A-Za-z0-9_-]+)/(?P=name)-(?P<version>[^/]+)\.crate")
NPM_URL = re.compile(r"https://registry\.npmjs\.org/(?P<name>(?:@[a-z0-9._~-]+/)?[a-z0-9._~-]+)/-/(?P<base>[a-z0-9._~-]+)-(?P<version>[^/]+)\.tgz")
UBUNTU_URL = re.compile(r"https://launchpad\.net/ubuntu/\+source/(?P<source>[a-z0-9][a-z0-9+.-]+)/(?P<version>[A-Za-z0-9.+~:-]+)")
HTTPS_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::\d+)?/\S*")
#: GitHub's archive of a tag: the file name is the tag, which upstream often writes without the dots of the version (WiX "wix3141rtm" is 3.14.1)
GITHUB_TAG_ARCHIVE = re.compile(r"https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)/archive/refs/tags/(?P<tag>[^/?#]+?)\.(?:tar\.gz|zip)")


def _names_version(name: str, version: str) -> bool:
    """The whole version is a token of the name, optionally written with a leading v ("nsis-3.11-src", "nsis_tauri_utils-v0.5.3"): 3.1 is not in
    3.11, 1.2.3 is not in 1.2.3.4."""
    return bool(version) and re.search(rf"(?<![0-9A-Za-z])v?{re.escape(version)}(?![0-9A-Za-z]|\.\d)", name) is not None


#: upstream tags that write the version without its dots, so the tag alone cannot say which version it is (wix3141rtm could be 3.1.41): each one
#: is stated here, with the version upstream's own release of that tag gives ("WiX Toolset v3.14.1"); any other tag must carry the version
TAG_VERSIONS = {("wixtoolset", "wix3", "wix3141rtm"): "3.14.1"}


def _tag_names_version(repo: tuple[str, str], tag: str, version: str) -> bool:
    """A GitHub tag of `repo` names the version: as a token ("nsis_tauri_utils-v0.5.3"), or as stated in TAG_VERSIONS."""
    return _names_version(tag, version) or TAG_VERSIONS.get((repo[0].lower(), repo[1].lower(), tag)) == version


def _norm(v: str) -> str:
    return v.strip().lower().replace("_", "-")


def _pep503(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _names_project(row_name: str, project: str) -> bool:
    """The row is of that PyPI project: the same name (PEP 503), or a display name that starts with it or names it in parentheses
    ("PyInstaller (bootloader + ...)", "Mozilla CA certificate bundle (certifi/cacert.pem)")."""
    want = _pep503(project)
    if _pep503(row_name) == want or _pep503(row_name.split(" (", 1)[0]) == want:
        return True
    inner = re.findall(r"\(([^()]*)\)", row_name)
    return any(want in re.split(r"[^a-z0-9-]+", _pep503(x)) for x in inner)


def classify(c: dict) -> tuple[str, dict, list[str]]:
    """(kind, facts, problems): which registry the address is, and the name and version the address itself carries, against the row's version."""
    url, version = c["url"], c["version"]
    if c["section"] == 4:
        reason = c.get("reason", "no-source")
        return "none", {}, [f"{(c['name'] + ' ' + version).strip()}: {REASONS[reason]} [reason {reason}] (section 4: {c.get('why', '')})"]
    if not HTTPS_URL.fullmatch(url or ""):
        return "none", {}, [f"{c['name']} {version}: the source given ({url!r}) is not an https address"]
    if (m := PYPI_URL.fullmatch(url)):
        f = urllib.parse.unquote(m.group("file"))
        s = SDIST.fullmatch(f)
        if not s:
            return "pypi", {"file": f}, [f"{c['name']} {version}: {f} is not a source distribution (sdist)"]
        facts = {"file": f, "project": s.group("project"), "version": s.group("version")}
        p = [] if _norm(s.group("version")) == _norm(version) else [f"{c['name']} {version}: the offered sdist {f} is version {s.group('version')}, not {version}"]
        if not _names_project(c["name"], s.group("project")):
            p.append(f"{c['name']} {version}: the offered sdist {f} is of project {s.group('project')}, not of {c['name']}")
        return "pypi", facts, p
    for rx in (CRATE_API, CRATE_STATIC):
        if (m := rx.fullmatch(url)):
            facts = {"name": m.group("name"), "version": m.group("version")}
            p = [] if m.group("version") == version else [f"{c['name']} {version}: the offered crate address is version {m.group('version')}"]
            if m.group("name") != c["name"]:
                p.append(f"{c['name']} {version}: the offered crate address is crate {m.group('name')}")
            return "crate", facts, p
    if (m := NPM_URL.fullmatch(url)):
        name = m.group("name")
        facts = {"name": name, "version": version}
        want = f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"
        p = [] if url == want else [f"{c['name']} {version}: the offered npm tarball {url} is not the registry's tarball of {name} {version} ({want})"]
        if name != c["name"]:
            p.append(f"{c['name']} {version}: the offered npm tarball is of package {name}")
        return "npm", facts, p
    if (m := UBUNTU_URL.fullmatch(url)):
        facts = {"source": m.group("source"), "version": m.group("version")}
        return "ubuntu", facts, ([] if m.group("version") == version else
                                 [f"{c['name']} {version}: the offered Ubuntu source is version {m.group('version')}"])
    leaf = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])
    facts = {"file": leaf}
    tag = GITHUB_TAG_ARCHIVE.fullmatch(url)
    if tag and _tag_names_version((tag.group("owner"), tag.group("repo")), urllib.parse.unquote(tag.group("tag")), version):
        facts["tag"] = urllib.parse.unquote(tag.group("tag"))
    elif not _names_version(leaf, version):
        return "generic", {}, [f"{c['name']} {version}: the offered address {url} does not name version {version!r} in its file name"]
    if not (SHA256.fullmatch((c.get("digest") or "").lower()) or INTEGRITY.fullmatch(c.get("digest") or "")):
        return "generic", facts, [f"{c['name']} {version}: the offer gives no sha256 or integrity for {url}, so the bytes served there cannot be "
                                           "shown to be that exact version"]
    return "generic", facts, []


# ── anonymous, bounded HTTP ─────────────────────────────────────────────────────────────────────────────────────────────────────────

class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        if not newurl.startswith("https://"):
            raise NotServed(req.full_url, code, f"redirected to a non-https address {newurl}")
        new = super().redirect_request(req, fp, code, msg, hdrs, newurl)
        if new is not None:
            new.remove_header("Authorization")
        return new


class Http:
    """The live client: no credentials of any kind (no Authorization header, no netrc, no cookies), https only. Each request, its body read
    included, is tried up to `retries` times with backoff on 429/5xx and network errors; every socket operation has a timeout."""

    def __init__(self, timeout: int = TIMEOUT, retries: int = RETRIES, sleep=time.sleep):
        self.timeout, self.retries, self.sleep = timeout, retries, sleep
        self.opener = urllib.request.build_opener(_HttpsOnly, urllib.request.ProxyHandler())

    def _do(self, url: str, read, method: str = "GET", headers: dict | None = None, timeout: int | None = None):
        """read(response) -> value, inside the retry loop (a body cut off mid-read is retried like a refused connection)."""
        if not url.startswith("https://"):
            raise NotServed(url, None, "not an https address")
        last: Exception | None = None
        for i in range(self.retries):
            req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})})
            try:
                with self.opener.open(req, timeout=timeout or self.timeout) as r:
                    return read(r)
            except urllib.error.HTTPError as e:
                e.close()
                if e.code in (429, 500, 502, 503, 504) and i + 1 < self.retries:
                    last = e
                    self.sleep(2 ** i)
                    continue
                raise NotServed(url, e.code) from None
            except NotServed:
                raise
            except Exception as e:                                       # noqa: BLE001  (network, cut-off body: retried, then reported)
                last = e
                if i + 1 < self.retries:
                    self.sleep(2 ** i)
        raise NotServed(url, None, f"{type(last).__name__}: {last}")

    def json(self, url: str) -> tuple[int, object]:
        def read(r):
            body = r.read()
            try:
                return r.status, json.loads(body.decode("utf-8"))
            except ValueError:
                raise NotServed(url, r.status, "the answer is not JSON") from None
        return self._do(url, read, headers={"Accept": "application/json"})

    def text(self, url: str) -> tuple[int, str]:
        return self._do(url, lambda r: (r.status, r.read().decode("utf-8", errors="replace")))

    def head(self, url: str) -> int:
        """The status of the address (after redirects); a server that refuses HEAD is asked for its first byte."""
        try:
            return self._do(url, lambda r: r.status, method="HEAD")
        except NotServed as e:
            if e.status not in (403, 405, 501):
                raise
        return self._do(url, lambda r: r.status, headers={"Range": "bytes=0-0"})

    def digests(self, url: str) -> tuple[int, dict, int]:
        """Downloads the address (at most MAX_DOWNLOAD bytes) and returns its sha256 (hex) and its sha256/384/512 integrity values (SRI)."""
        def read(r):
            hs, n = {a: hashlib.new(a) for a in ("sha256", "sha384", "sha512")}, 0
            while chunk := r.read(1 << 20):
                n += len(chunk)
                if n > MAX_DOWNLOAD:
                    raise NotServed(url, r.status, f"larger than {MAX_DOWNLOAD} bytes")
                for h in hs.values():
                    h.update(chunk)
            out = {"sha256": hs["sha256"].hexdigest()}
            out.update({f"{a}-": f"{a}-" + base64.b64encode(h.digest()).decode() for a, h in hs.items()})
            return r.status, out, n
        return self._do(url, read, timeout=DOWNLOAD_TIMEOUT)


# ── checking one component ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def _crate_index_path(name: str) -> str:
    n = name.lower()
    if len(n) <= 2:
        return f"{len(n)}/{n}"
    if len(n) == 3:
        return f"3/{n[0]}/{n}"
    return f"{n[:2]}/{n[2:4]}/{n}"


def _ask(rec: dict, url: str, fn, *a):
    """Calls fn(url, *a), recording the address and its status; returns fn's result or None (the record says why)."""
    entry = {"url": url}
    rec["requests"].append(entry)
    try:
        out = fn(url, *a)
    except NotServed as e:
        entry["status"] = e.status
        if e.why:
            entry["error"] = e.why
        return None
    entry["status"] = out[0] if isinstance(out, tuple) else out
    return out


def check_component(c: dict, http, cache: dict | None = None) -> dict:
    """The report record of one component; rec["problems"] empty means its exact-version source is available where the offer says."""
    cache = cache if cache is not None else {}
    kind, facts, probs = classify(c)
    rec = {"name": c["name"], "version": c["version"], "licence": c["licence"], "group": c["group"], "section": c["section"], "url": c["url"],
           "kind": kind, "offered_digest": c.get("digest", ""), "registry_digest": None, "digest_match": None, "requests": [], "problems": list(probs)}
    rec["copyleft"] = bool(COPYLEFT.search(c["licence"] or ""))
    rec["upstream_only"] = rec["copyleft"] and not OWN_HOSTED.match(c["url"] or "")
    if c["section"] == 4:
        rec["reason"] = c.get("reason", "no-source")
    if facts.get("tag"):
        rec["tag"] = facts["tag"]
    label = f"{c['name']} {c['version']}"
    offered = (c.get("digest") or "").strip()
    if SHA256.fullmatch(offered.lower()) or SHA1.fullmatch(offered.lower()):
        offered = offered.lower()
    elif offered and not INTEGRITY.fullmatch(offered) and not NO_DIGEST.fullmatch(offered) and c["section"] in (2, 3):
        probs = probs + [f"{label}: the offered digest {offered[:40]!r} is neither a sha256, a sha1, an integrity value nor a stated absence of one"]
        rec["problems"] = list(probs)
    if probs:
        rec["result"] = "no-source" if kind == "none" else "mismatch"
        return rec

    cats: list[str] = []

    def fail(cat: str, msg: str):
        """mismatch: the registry has other bytes or another address; missing: it does not have the version or file (404/410 counts); error: no
        answer after the retries, or a server error (refuses too)."""
        if cat == "unserved":
            last = rec["requests"][-1].get("status") if rec["requests"] else None
            cat = "missing" if isinstance(last, int) and 400 <= last < 500 else "error"     # 404/410/403: not there for anyone
        cats.append(cat)
        rec["problems"].append(msg)

    def compare(registry: str | None, what: str):
        rec["registry_digest"] = registry
        if registry is None:
            return
        if not (SHA256.fullmatch(offered) or SHA1.fullmatch(offered) or INTEGRITY.fullmatch(offered)):
            rec["digest_match"] = None
            rec["notes"] = f"the offer gives no {what} to compare ({offered or 'empty'}); the registry's is recorded"
            return
        rec["digest_match"] = offered == registry
        if not rec["digest_match"]:
            fail("mismatch", f"{label}: the offered {what} {offered[:24]}... is not the registry's {registry[:24]}...")

    if kind == "pypi":
        got = _ask(rec, f"https://pypi.org/pypi/{urllib.parse.quote(facts['project'])}/{urllib.parse.quote(facts['version'])}/json", http.json)
        files = [u for u in (got[1].get("urls") or [])] if got and isinstance(got[1], dict) else None
        mine = [u for u in files or [] if u.get("filename") == facts["file"]]
        if got is None:
            fail("unserved", f"{label}: PyPI does not publish {facts['project']} {facts['version']}")
        elif not mine:
            fail("missing", f"{label}: PyPI's release {facts['project']} {facts['version']} has no file {facts['file']}")
        else:
            compare((mine[0].get("digests") or {}).get("sha256"), "sha256")
            if mine[0].get("url") != c["url"]:
                fail("mismatch", f"{label}: PyPI serves {facts['file']} at {mine[0].get('url')}, not at the offered address")
        if _ask(rec, c["url"], http.head) is None:
            fail("unserved", f"{label}: the offered sdist is not served")
    elif kind == "crate":
        path = _crate_index_path(facts["name"])
        with cache.setdefault(("lock", path), threading.Lock()):       # one fetch of an index file, however many versions of the crate are asked
            if path not in cache:
                cache[path] = _ask(rec, f"https://index.crates.io/{path}", http.text)
            else:
                rec["requests"].append({"url": f"https://index.crates.io/{path}", "status": cache[path][0] if cache[path] else None, "cached": True})
        idx = cache[path]
        if idx is None:
            last = rec["requests"][-1].get("status")
            fail("missing" if isinstance(last, int) and 400 <= last < 500 else "error", f"{label}: the crates.io index of {facts['name']} could not be read")
        entry = None
        if idx is not None:
            for line in idx[1].splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("name", "").lower() == facts["name"].lower() and e.get("vers") == facts["version"]:
                    entry = e
        if entry is None and idx is not None:
            fail("missing", f"{label}: the crates.io index does not list {facts['name']} {facts['version']}")
        elif entry is None:
            pass
        else:
            rec["yanked"] = bool(entry.get("yanked"))
            compare(entry.get("cksum"), "sha256")
        static = f"https://static.crates.io/crates/{facts['name']}/{facts['name']}-{urllib.parse.quote(facts['version'], safe='')}.crate"
        if _ask(rec, static, http.head) is None:
            fail("unserved", f"{label}: static.crates.io does not serve {facts['name']}-{facts['version']}.crate")
    elif kind == "npm":
        name = facts["name"].replace("/", "%2F") if facts["name"].startswith("@") else facts["name"]
        got = _ask(rec, f"https://registry.npmjs.org/{name}/{urllib.parse.quote(facts['version'])}", http.json)
        dist = got[1].get("dist") if got and isinstance(got[1], dict) else None
        if not dist:
            fail("unserved", f"{label}: the npm registry does not publish {facts['name']} {facts['version']}")
        else:
            if SHA1.fullmatch(offered):
                compare(dist.get("shasum"), "sha1")
            else:
                compare(dist.get("integrity"), "integrity")
            if dist.get("tarball") != c["url"]:
                fail("mismatch", f"{label}: the npm registry names {dist.get('tarball')} as the tarball, not the offered address")
        if rec["copyleft"]:                                             # its hosted copy is found by the sha256 of these bytes
            got = _ask(rec, c["url"], http.digests)
            if got is None:
                fail("unserved", f"{label}: the offered npm tarball is not served")
            else:
                rec["bytes_sha256"] = got[1]["sha256"]
                if INTEGRITY.fullmatch(offered) and got[1].get(offered.split("-", 1)[0] + "-") != offered:
                    fail("mismatch", f"{label}: the bytes of the offered npm tarball are not the offered integrity")
        elif _ask(rec, c["url"], http.head) is None:
            fail("unserved", f"{label}: the offered npm tarball is not served")
    elif kind == "ubuntu":
        q = urllib.parse.urlencode({"ws.op": "getPublishedSources", "source_name": facts["source"], "exact_match": "true", "version": facts["version"],
                                    "ws.size": "10"})
        got = _ask(rec, f"https://api.launchpad.net/1.0/ubuntu/+archive/primary?{q}", http.json)
        pubs = [p for p in ((got[1].get("entries") or []) if got and isinstance(got[1], dict) else [])
                if p.get("source_package_name") == facts["source"] and p.get("source_package_version") == facts["version"] and p.get("self_link")]
        if got is None:
            fail("unserved", f"{label}: the Ubuntu archive's publishing record could not be read")
        elif not pubs:
            fail("missing", f"{label}: the Ubuntu archive does not publish source {facts['source']} {facts['version']}")
        else:
            files = _ask(rec, pubs[0]["self_link"] + "?ws.op=sourceFileUrls&include_meta=true", http.json)
            listed = files[1] if files and isinstance(files[1], list) else []
            if not listed:
                fail("missing", f"{label}: the archive lists no file of source {facts['source']} {facts['version']}")
            listed = [f for f in listed if isinstance(f, dict) and str(f.get("url", "")).startswith("https://")] if files else []
            if files and not listed:
                fail("missing", f"{label}: the archive lists no https file of source {facts['source']} {facts['version']}")
            rec["registry_files"] = [{"url": f.get("url"), "sha256": f.get("sha256")} for f in listed]
            for f in listed:
                if _ask(rec, f["url"], http.head) is None:
                    fail("unserved", f"{label}: the archive does not serve {f['url']}")
        if _ask(rec, c["url"], http.head) is None:
            fail("unserved", f"{label}: the offered Launchpad page is not served")
    else:                                                               # generic: downloaded and hashed (classify required a digest)
        got = _ask(rec, c["url"], http.digests)
        if got is None:
            fail("unserved", f"{label}: the offered address is not served")
        else:
            have = got[1]["sha256"] if SHA256.fullmatch(offered) else got[1].get(offered.split("-", 1)[0] + "-")
            rec["bytes_sha256"] = got[1]["sha256"]
            rec["registry_digest"], rec["size"], rec["digest_source"] = have, got[2], "downloaded and hashed"
            rec["digest_match"] = have == offered
            if not rec["digest_match"]:
                fail("mismatch", f"{label}: the bytes served at the offered address hash to {str(have)[:24]}..., not the offered {offered[:24]}...")
    rec["result"] = ("mismatch" if "mismatch" in cats else "missing" if "missing" in cats else "error") if rec["problems"] else "ok"
    return rec


def _checked(c: dict, http, cache: dict, deadline: float | None) -> dict:
    """check_component that cannot crash the run: an unexpected answer (a missing field, a body that is not what the registry documents) or the
    run's deadline becomes this component's refusal, recorded like any other."""
    base = {"name": c["name"], "version": c["version"], "licence": c["licence"], "group": c["group"], "section": c["section"], "url": c["url"],
            "kind": None, "offered_digest": c.get("digest", ""), "registry_digest": None, "digest_match": None, "requests": [],
            "copyleft": bool(COPYLEFT.search(c["licence"] or "")),
            "upstream_only": bool(COPYLEFT.search(c["licence"] or "")) and not OWN_HOSTED.match(c["url"] or ""), "result": "error"}
    if deadline is not None and time.monotonic() > deadline:
        return {**base, "problems": [f"{c['name']} {c['version']}: not checked before the run's deadline"]}
    try:
        return check_component(c, http, cache)
    except Exception as e:                                               # noqa: BLE001  (recorded and refused, never swallowed)
        return {**base, "problems": [f"{c['name']} {c['version']}: the check could not complete ({type(e).__name__}: {e})"]}


# ── a whole set of offers ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def _copy_digests(r: dict) -> tuple[set, set]:
    """(the digests the offer's hosted rows must give, the sha256 values the hosted files must have) for a copyleft component's exact source: a
    PyPI sdist or crate by its verified sha256; an npm or other file by the bytes downloaded from its address (and the offered integrity); an
    Ubuntu source package by every file the archive publishes for that version."""
    offered = (r.get("offered_digest") or "").strip()
    offered = offered.lower() if SHA256.fullmatch(offered.lower()) else offered
    if r["kind"] == "ubuntu":
        files = {f.get("sha256") for f in r.get("registry_files") or [] if f.get("sha256")}
        return files, files
    if r["kind"] in ("pypi", "crate"):
        return {offered}, {offered}
    if r["kind"] in ("npm", "generic"):
        b = r.get("bytes_sha256")
        return ({offered} if offered else set()) | ({b} if b and not INTEGRITY.fullmatch(offered) else set()), ({b} if b else set())
    return set(), set()


def hosted_problems(r: dict, rows_by_inst: dict, hosted_assets: set | None) -> list[str]:
    """Owner ruling 2026-12-26: every copyleft component's exact source is also hosted by this project, on the GitHub Release of the version. Each
    installer's offer must name the hosted copy (file and digest), the digests must be the exact source's, and (hosted_assets: the sha256 values of
    the release's assets, or of the files staged for it) each file must be there. Records r["hosted"]."""
    label = f"{r['name']} {r['version']}"
    want_digests, want_sha = _copy_digests(r)
    named, out, status = [], [], "ok"
    for inst in r["installers"]:
        rows = rows_by_inst.get(inst, {}).get((r["name"], r["version"]), [])
        if not rows:
            out.append(f"{label}: a copyleft component whose offer names no hosted copy of its exact source (owner ruling 2026-12-26: host exact copies)")
            status = "not-named"
            continue
        got = {(x["digest"].lower() if SHA256.fullmatch(x["digest"].lower()) else x["digest"]) for x in rows}
        named += [{"file": x["file"], "digest": x["digest"]} for x in rows]
        if not want_digests or got != want_digests:
            out.append(f"{label}: the hosted copy the offer names ({', '.join(sorted(x['file'] for x in rows))}) is not the exact source "
                       "(its digests are not the verified upstream file's)")
            status = "mismatch"
    if hosted_assets is not None and status == "ok":
        missing = sorted(want_sha - hosted_assets) if want_sha else ["(no sha256 known)"]
        if missing:
            out.append(f"{label}: its hosted copy is not on the release (no asset with sha256 {', '.join(m[:16] for m in missing)})")
            status = "missing"
    elif hosted_assets is None and status == "ok":
        status = "named, not checked against a release"
    seen = []
    r["hosted"] = {"status": status, "files": [x for x in named if not (x in seen or seen.append(x))], "sha256": sorted(want_sha)}
    return out


def proprietary_ok(r: dict, notices: dict | None) -> str | None:
    """Why a vendor-binary-only row is not accepted as a proprietary redistributable, or None when it is: an exact version, and its notice in the
    THIRD_PARTY_NOTICES.txt of every installer that names it."""
    if not EXACT_VERSION.fullmatch(r.get("version") or ""):
        return "it names no exact version"
    if notices is None:
        return "the installers' THIRD_PARTY_NOTICES.txt were not given, so its notice cannot be checked"
    line = re.compile(rf"^\[\d+\] {re.escape(r['name'])} {re.escape(r['version'])} - (?!.*(?:TEXT NOT FOUND|not a third-party notice))", re.M)
    for inst in r["installers"]:
        if not any(line.search(t) for t in notices.get(inst) or []):
            return f"{inst}'s THIRD_PARTY_NOTICES.txt carries no notice of it"
    return None


def check_offers(offers: dict, http=None, workers: int = 8, deadline_s: float | None = DEADLINE, hosted_assets: set | None = None,
                 notices: dict | None = None) -> tuple[dict, list[str]]:
    """offers: {installer name: [SOURCE-OFFER.md texts] or None}. (report, problems). Each distinct component (kind, address, version, digest) is
    asked once and its problems attributed to every installer whose offer names it. hosted_assets: the sha256 values of the files on (or staged for)
    the release, against which the hosted copies are checked (None: they are checked as named, not as present). notices: {installer name:
    [THIRD_PARTY_NOTICES.txt texts]}, which a proprietary redistributable's notice must be in."""
    http = http or Http()
    probs: list[str] = []
    seen: dict[tuple, dict] = {}
    named: dict[tuple, set] = {}
    limits: dict[str, str] = {}
    rows_by_inst: dict[str, dict] = {}
    for inst, texts in sorted(offers.items()):
        if texts is None:
            probs.append(f"{inst}: could not be opened, so its third-party sources cannot be checked (the gate fails closed)")
            continue
        if not texts:
            probs.append(f"{inst}: no SOURCE-OFFER.md, so it names no third-party source")
            continue
        for text in texts:
            comps, p, lim = parse_offer(text)
            probs += [f"{inst}: {x}" for x in p]
            for x in lim:
                limits[x["id"]] = x["text"]
            for c in comps:
                if c["section"] == "hosted":
                    rows_by_inst.setdefault(inst, {}).setdefault((c["name"], c["version"]), []).append(c)
                    continue
                key = (c["section"], c["name"], c["version"], c["url"], c.get("digest", ""))
                seen.setdefault(key, c)
                named.setdefault(key, set()).add(inst)
    cache: dict = {}
    keys = sorted(seen, key=lambda k: (k[3], k[1], k[2]))
    records: dict[tuple, dict] = {}
    deadline = time.monotonic() + deadline_s if deadline_s else None
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, MAX_WORKERS))) as pool:
        futs = {pool.submit(_checked, seen[k], http, cache, deadline): k for k in keys}
        for f in concurrent.futures.as_completed(futs):
            records[futs[f]] = f.result()
    comps_out = []
    for k in keys:
        r = records[k]
        r["installers"] = sorted(named[k])
        if r.get("reason") in ACCEPTED_AS and r["result"] == "no-source":
            why = proprietary_ok(r, notices)
            if why is None and COPYLEFT.search(r.get("licence") or ""):
                why = "its licence is a copyleft one"
            if why is None:
                # only the no-source problem is lifted; any other problem of the row still refuses
                rest = [x for x in r["problems"] if f"[reason {r['reason']}]" not in x]
                r.update(result=ACCEPTED_AS[r["reason"]] if not rest else r["result"], problems=rest, notice="present")
            else:
                r["problems"] = [f"{x} (not accepted as a proprietary redistributable: {why})" for x in r["problems"]]
        if r.get("copyleft") and r["kind"] not in ("none", None) and r["result"] == "ok":
            hp = hosted_problems(r, rows_by_inst, hosted_assets)
            if hp:
                r["problems"] += hp
                r["result"] = "mismatch" if r["hosted"]["status"] == "mismatch" else "hosted-copy-missing"
        r["upstream_only"] = bool(r.get("copyleft")) and r["kind"] not in ("none", None) and (r.get("hosted") or {}).get("status") in (None, "not-named")
        comps_out.append(r)
        for p in r["problems"]:
            probs += [f"{inst}: {p}" for inst in r["installers"]]
    for inst, rows in sorted(rows_by_inst.items()):
        for (n, v) in sorted(rows):
            if not any((n, v) == (r["name"], r["version"]) and inst in r["installers"] for r in comps_out):
                probs.append(f"{inst}: the hosted copy of {n} {v} is of no component the offer lists")
    summary: dict = {}
    for r in comps_out:
        summary[r["result"]] = summary.get(r["result"], 0) + 1
    report = {"schema": SCHEMA, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "anonymous": True,
              "installers": sorted(offers), "summary": summary, "upstream_only": sorted({f"{r['name']} {r['version']}" for r in comps_out if r["upstream_only"]}),
              "hosted_copies": [{"component": f"{r['name']} {r['version']}", **r["hosted"]} for r in comps_out if r.get("hosted")],
              "hosted_checked_against_release": hosted_assets is not None,
              "proprietary_redistributable": sorted(f"{r['name']} {r['version']}".strip() for r in comps_out if r["result"] == "proprietary-redistributable"),
              "yanked": sorted(f"{r['name']} {r['version']}" for r in comps_out if r.get("yanked")),
              "no_source_by_reason": {why: sorted(f"{r['name']} {r['version']}".strip() for r in comps_out if r.get("reason") == why)
                                      for why in sorted({r["reason"] for r in comps_out if r.get("reason")})},
              "components": comps_out, "not_enumerated": [{"id": k, "text": v} for k, v in sorted(limits.items())], "problems": probs}
    return report, probs


def hosted_from_directory(directory: Path) -> set:
    """The sha256 of every regular file in a directory (the files staged for a release)."""
    return {hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.iterdir()) if p.is_file() and not p.is_symlink()}


def hosted_from_release(release: dict) -> set:
    """The sha256 of every asset of a GitHub Release (gh api .../releases/tags/T), from the API's digest of each."""
    return {str(a.get("digest"))[7:] for a in (release or {}).get("assets") or [] if str(a.get("digest") or "").startswith("sha256:")}


def _main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--offer", action="append", required=True, type=Path)
    c.add_argument("--notices", action="append", default=[], type=Path, help="THIRD_PARTY_NOTICES.txt of each --offer, in the same order")
    c.add_argument("--hosted-dir", action="append", default=[], type=Path, help="files staged for the release: the hosted copies must be among them")
    c.add_argument("--release-json", type=Path, help="the GitHub Release (gh api): the hosted copies must be among its assets")
    c.add_argument("--report", required=True, type=Path)
    c.add_argument("--workers", type=int, default=8)
    a = ap.parse_args(argv)
    if a.notices and len(a.notices) != len(a.offer):
        ap.error("--notices must be given once per --offer")
    offers = {str(p): [p.read_text(encoding="utf-8")] for p in a.offer}
    notices = {str(o): [n.read_text(encoding="utf-8")] for o, n in zip(a.offer, a.notices)} if a.notices else None
    hosted = None
    if a.hosted_dir or a.release_json:
        hosted = set()
        for d in a.hosted_dir:
            hosted |= hosted_from_directory(d)
        if a.release_json:
            hosted |= hosted_from_release(json.loads(a.release_json.read_text(encoding="utf-8")))
    report, probs = check_offers(offers, workers=a.workers, hosted_assets=hosted, notices=notices)
    a.report.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    for p in probs:
        print(f"THIRD-PARTY SOURCE REFUSED: {p}", file=sys.stderr)
    print(f"{len(report['components'])} components: {report['summary']}; upstream-only copyleft: {len(report['upstream_only'])}; "
          f"hosted copies: {len(report['hosted_copies'])}; proprietary redistributables: {len(report['proprietary_redistributable'])}; report {a.report}")
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(_main())
