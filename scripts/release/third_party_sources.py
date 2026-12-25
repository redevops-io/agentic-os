#!/usr/bin/env python3
"""Exact-version third-party sources, checked before an installer is distributed (owner decision 2026-12-25: exact-source availability is a mandatory
pre-publication check, so nothing is published first and backfilled later). Standard library only.

Every third-party component an installer's SOURCE-OFFER.md names (section 2: PyPI, npm, crates.io, runtime tarballs, Ubuntu source packages; section
3: parts the installer tools add) must have its source available at the exact version named, at the address the offer gives or at the registry's
own source address for that exact version:

  pypi     the offered files.pythonhosted.org sdist; PyPI's JSON API for that project and version must list that file, with the offered sha256
  crate    the crates.io .crate of that name and version: the sparse index (index.crates.io) must list the version with the offered checksum, and
           static.crates.io must serve the .crate (the offered crates.io API download address redirects there)
  npm      the offered registry.npmjs.org tarball; the registry's record of that version must name it, with the offered integrity
  ubuntu   the offered launchpad.net/ubuntu/+source/<source>/<version>: the archive must publish that exact source version, and serve every file of it
  generic  any other https address: it must be served, and when the offer gives a sha256 the bytes are downloaded and hashed
A component section 4 names without a source, an address that does not carry the row's exact version, a file the registry does not publish, a
digest that differs, or an address that is not served refuses: no newer or older version is ever substituted.

Every request is anonymous (no credentials, no token), bounded (timeouts, retries with backoff on 429/5xx/network errors, a concurrency cap) and
recorded: the JSON report lists each component, each address asked, the HTTP status, and the registry's digest next to the offered one. A copyleft
component (MPL, LGPL, GPL, EPL, AGPL) whose source address is upstream's rather than a copy this project hosts is marked upstream_only in the report;
that does not refuse (owner decision pending).

    third_party_sources.py check --offer SOURCE-OFFER.md [--offer ...] --report report.json [--workers 8]
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SCHEMA = "redevops.third-party-sources/1"
USER_AGENT = "agentic-os-source-gate (+https://github.com/redevops-io/agentic-os)"
COPYLEFT = re.compile(r"\b(?:AGPL|LGPL|GPL|MPL|EPL)\b|General Public License|Mozilla Public|Eclipse Public", re.I)
#: where a copy hosted by this project would live (a release asset of one of its repositories)
OWN_HOSTED = re.compile(r"https://github\.com/redevops-io/[A-Za-z0-9_.-]+/releases/download/")
SHA256 = re.compile(r"[0-9a-f]{64}")
INTEGRITY = re.compile(r"sha(?:256|384|512)-[A-Za-z0-9+/=]+")
SECTION2 = "## 2."
TP_HEADER = ["component", "version", "declared licence", "source", "sha256 / integrity"]
INSTALLER_HEADER = ["component", "version", "declared licence", "in", "source", "evidence"]
#: section 4, a generated row of a component that ships with no source named: "- <name> <version|(version unknown)> (<licence>): <why>"
NO_SOURCE_ROW = re.compile(r"^- (?P<name>.+?) (?P<version>\(version unknown\)|\S+) \((?P<licence>[^()]*)\): (?P<why>.*)$")
LIMIT_ROW = re.compile(r"^- (L-[A-Z0-9-]+): (.*)$")
TIMEOUT = 60
DOWNLOAD_TIMEOUT = 900
MAX_DOWNLOAD = 1 << 30
RETRIES = 3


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
            m = re.fullmatch(r"### (.+) \((\d+)\)", line)
            group, want, header = (m.group(1), int(m.group(2)), None) if m else (line[4:], None, None)
            if not m:
                probs.append(f"section 2 heading {line!r} does not give its number of components")
            continue
        cells = _cells(line)
        if section.startswith(SECTION2) and cells:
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
                if cells != INSTALLER_HEADER:
                    probs.append(f"section 3: unexpected table header {cells}")
                continue
            if all(set(c) <= set("-: ") for c in cells):
                continue
            if len(cells) != len(INSTALLER_HEADER):
                probs.append(f"section 3: a row with {len(cells)} columns: {line[:120]}")
                continue
            comps.append({"section": 3, "group": f"installer tools ({cells[3]})", "name": cells[0], "version": cells[1], "licence": cells[2],
                          "url": cells[4], "digest": ""})
        elif section.startswith("## 4.") and line.startswith("- "):
            if (lm := LIMIT_ROW.match(line)):
                limits.append({"id": lm.group(1), "text": lm.group(2)})
            elif (m := NO_SOURCE_ROW.match(line)):
                comps.append({"section": 4, "group": "no source named", "name": m.group("name"), "version": m.group("version"),
                              "licence": m.group("licence"), "url": "", "digest": "", "why": m.group("why")})
    close_group()
    if not any(c["section"] == 2 for c in comps) and SECTION2 not in text:
        probs.append("the source offer has no section 2 (third-party components): its third-party sources cannot be checked")
    return comps, probs, limits


# ── classifying an address ──────────────────────────────────────────────────────────────────────────────────────────────────────────

SDIST = re.compile(r"(?P<project>.+)-(?P<version>[^-]+?)\.(?:tar\.gz|tar\.bz2|tar\.xz|zip|tgz)")
PYPI_URL = re.compile(r"https://files\.pythonhosted\.org/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/(?P<file>[^/?#]+)")
CRATE_API = re.compile(r"https://crates\.io/api/v1/crates/(?P<name>[A-Za-z0-9_-]+)/(?P<version>[^/]+)/download")
CRATE_STATIC = re.compile(r"https://static\.crates\.io/crates/(?P<name>[A-Za-z0-9_-]+)/(?P=name)-(?P<version>[^/]+)\.crate")
NPM_URL = re.compile(r"https://registry\.npmjs\.org/(?P<name>(?:@[a-z0-9._~-]+/)?[a-z0-9._~-]+)/-/(?P<base>[a-z0-9._~-]+)-(?P<version>[^/]+)\.tgz")
UBUNTU_URL = re.compile(r"https://launchpad\.net/ubuntu/\+source/(?P<source>[a-z0-9][a-z0-9+.-]+)/(?P<version>[A-Za-z0-9.+~:-]+)")
HTTPS_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::\d+)?/\S*")


def _norm(v: str) -> str:
    return v.strip().lower().replace("_", "-")


def classify(c: dict) -> tuple[str, dict, list[str]]:
    """(kind, facts, problems): which registry the address is, and the name and version the address itself carries, against the row's version."""
    url, version = c["url"], c["version"]
    if c["section"] == 4:
        return "none", {}, [f"{c['name']} {version}: shipped with no source named (section 4: {c.get('why', '')})"]
    if not HTTPS_URL.fullmatch(url or ""):
        return "none", {}, [f"{c['name']} {version}: the source given ({url!r}) is not an https address"]
    if (m := PYPI_URL.fullmatch(url)):
        f = urllib.parse.unquote(m.group("file"))
        s = SDIST.fullmatch(f)
        if not s:
            return "pypi", {"file": f}, [f"{c['name']} {version}: {f} is not a source distribution (sdist)"]
        facts = {"file": f, "project": s.group("project"), "version": s.group("version")}
        return "pypi", facts, ([] if _norm(s.group("version")) == _norm(version) else
                               [f"{c['name']} {version}: the offered sdist {f} is version {s.group('version')}, not {version}"])
    for rx in (CRATE_API, CRATE_STATIC):
        if (m := rx.fullmatch(url)):
            facts = {"name": m.group("name"), "version": m.group("version")}
            p = [] if m.group("version") == version else [f"{c['name']} {version}: the offered crate address is version {m.group('version')}"]
            if m.group("name") != c["name"]:
                p.append(f"{c['name']} {version}: the offered crate address is crate {m.group('name')}")
            return "crate", facts, p
    if (m := NPM_URL.fullmatch(url)):
        facts = {"name": m.group("name"), "version": m.group("version")}
        return "npm", facts, ([] if m.group("version") == version else [f"{c['name']} {version}: the offered npm tarball is version {m.group('version')}"])
    if (m := UBUNTU_URL.fullmatch(url)):
        facts = {"source": m.group("source"), "version": m.group("version")}
        return "ubuntu", facts, ([] if m.group("version") == version else
                                 [f"{c['name']} {version}: the offered Ubuntu source is version {m.group('version')}"])
    leaf = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])
    if not version or version not in leaf:
        return "generic", {}, [f"{c['name']} {version}: the offered address {url} does not name version {version!r} in its file name"]
    return "generic", {"file": leaf}, []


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
    """The live client: no credentials of any kind (no Authorization header, no netrc, no cookies), https only, retries with backoff."""

    def __init__(self, timeout: int = TIMEOUT, retries: int = RETRIES, sleep=time.sleep):
        self.timeout, self.retries, self.sleep = timeout, retries, sleep
        self.opener = urllib.request.build_opener(_HttpsOnly, urllib.request.ProxyHandler())

    def _open(self, url: str, method: str = "GET", headers: dict | None = None, timeout: int | None = None):
        if not url.startswith("https://"):
            raise NotServed(url, None, "not an https address")
        last: Exception | None = None
        for i in range(self.retries):
            req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})})
            try:
                return self.opener.open(req, timeout=timeout or self.timeout)
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and i + 1 < self.retries:
                    last = e
                    self.sleep(2 ** i)
                    continue
                raise NotServed(url, e.code) from None
            except NotServed:
                raise
            except Exception as e:                                       # noqa: BLE001  (network: retried, then reported)
                last = e
                if i + 1 < self.retries:
                    self.sleep(2 ** i)
        raise NotServed(url, None, f"{type(last).__name__}: {last}")

    def json(self, url: str) -> tuple[int, object]:
        with self._open(url, headers={"Accept": "application/json"}) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def text(self, url: str) -> tuple[int, str]:
        with self._open(url) as r:
            return r.status, r.read().decode("utf-8")

    def head(self, url: str) -> int:
        """The status of the address (after redirects); a server that refuses HEAD is asked for its first byte."""
        try:
            with self._open(url, method="HEAD") as r:
                return r.status
        except NotServed as e:
            if e.status not in (403, 405, 501):
                raise
        with self._open(url, headers={"Range": "bytes=0-0"}) as r:
            return r.status

    def sha256(self, url: str) -> tuple[int, str, int]:
        h, n = hashlib.sha256(), 0
        with self._open(url, timeout=DOWNLOAD_TIMEOUT) as r:
            status = r.status
            while chunk := r.read(1 << 20):
                n += len(chunk)
                if n > MAX_DOWNLOAD:
                    raise NotServed(url, status, f"larger than {MAX_DOWNLOAD} bytes")
                h.update(chunk)
        return status, h.hexdigest(), n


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
    rec["upstream_only"] = bool(COPYLEFT.search(c["licence"] or "")) and not OWN_HOSTED.match(c["url"] or "")
    label = f"{c['name']} {c['version']}"
    offered = (c.get("digest") or "").strip()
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
        if not (SHA256.fullmatch(offered) or INTEGRITY.fullmatch(offered)):
            rec["digest_match"] = None
            rec["notes"] = f"the offer gives no {what} to compare; the registry's is recorded"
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
        if path not in cache:
            cache[path] = _ask(rec, f"https://index.crates.io/{path}", http.text)
        else:
            rec["requests"].append({"url": f"https://index.crates.io/{path}", "status": cache[path][0] if cache[path] else None, "cached": True})
        idx = cache[path]
        entry = None
        if idx is not None:
            for line in idx[1].splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("name", "").lower() == facts["name"].lower() and e.get("vers") == facts["version"]:
                    entry = e
        if entry is None:
            fail("missing", f"{label}: the crates.io index does not list {facts['name']} {facts['version']}")
        else:
            rec["yanked"] = bool(entry.get("yanked"))
            compare(entry.get("cksum"), "sha256")
        static = f"https://static.crates.io/crates/{facts['name']}/{facts['name']}-{facts['version']}.crate"
        if _ask(rec, static, http.head) is None:
            fail("unserved", f"{label}: static.crates.io does not serve {facts['name']}-{facts['version']}.crate")
    elif kind == "npm":
        name = facts["name"].replace("/", "%2F") if facts["name"].startswith("@") else facts["name"]
        got = _ask(rec, f"https://registry.npmjs.org/{name}/{urllib.parse.quote(facts['version'])}", http.json)
        dist = got[1].get("dist") if got and isinstance(got[1], dict) else None
        if not dist:
            fail("unserved", f"{label}: the npm registry does not publish {facts['name']} {facts['version']}")
        else:
            compare(dist.get("integrity"), "integrity")
            if dist.get("tarball") != c["url"]:
                fail("mismatch", f"{label}: the npm registry names {dist.get('tarball')} as the tarball, not the offered address")
        if _ask(rec, c["url"], http.head) is None:
            fail("unserved", f"{label}: the offered npm tarball is not served")
    elif kind == "ubuntu":
        q = urllib.parse.urlencode({"ws.op": "getPublishedSources", "source_name": facts["source"], "exact_match": "true", "version": facts["version"],
                                    "ws.size": "10"})
        got = _ask(rec, f"https://api.launchpad.net/1.0/ubuntu/+archive/primary?{q}", http.json)
        pubs = [p for p in ((got[1].get("entries") or []) if got and isinstance(got[1], dict) else [])
                if p.get("source_package_name") == facts["source"] and p.get("source_package_version") == facts["version"]]
        if not pubs:
            fail("missing", f"{label}: the Ubuntu archive does not publish source {facts['source']} {facts['version']}")
        else:
            files = _ask(rec, pubs[0]["self_link"] + "?ws.op=sourceFileUrls&include_meta=true", http.json)
            listed = files[1] if files and isinstance(files[1], list) else []
            if not listed:
                fail("missing", f"{label}: the archive lists no file of source {facts['source']} {facts['version']}")
            rec["registry_files"] = [{"url": f.get("url"), "sha256": f.get("sha256")} for f in listed]
            for f in listed:
                if _ask(rec, f["url"], http.head) is None:
                    fail("unserved", f"{label}: the archive does not serve {f['url']}")
        if _ask(rec, c["url"], http.head) is None:
            fail("unserved", f"{label}: the offered Launchpad page is not served")
    else:                                                               # generic: served, and hashed when the offer gives a sha256
        if SHA256.fullmatch(offered):
            got = _ask(rec, c["url"], http.sha256)
            if got is None:
                fail("unserved", f"{label}: the offered address is not served")
            else:
                rec["registry_digest"], rec["size"] = got[1], got[2]
                rec["digest_match"] = got[1] == offered
                rec["digest_source"] = "downloaded and hashed"
                if not rec["digest_match"]:
                    fail("mismatch", f"{label}: the bytes served at the offered address have sha256 {got[1][:16]}..., not the offered {offered[:16]}...")
        elif _ask(rec, c["url"], http.head) is None:
            fail("unserved", f"{label}: the offered address is not served")
    rec["result"] = ("mismatch" if "mismatch" in cats else "missing" if "missing" in cats else "error") if rec["problems"] else "ok"
    return rec


# ── a whole set of offers ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def check_offers(offers: dict, http=None, workers: int = 8) -> tuple[dict, list[str]]:
    """offers: {installer name: [SOURCE-OFFER.md texts] or None}. (report, problems). Each distinct component (kind, address, version, digest) is
    asked once and its problems attributed to every installer whose offer names it."""
    http = http or Http()
    probs: list[str] = []
    seen: dict[tuple, dict] = {}
    named: dict[tuple, set] = {}
    limits: dict[str, str] = {}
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
                key = (c["section"], c["name"], c["version"], c["url"], c.get("digest", ""))
                seen.setdefault(key, c)
                named.setdefault(key, set()).add(inst)
    cache: dict = {}
    # crates first sorted by index path, so one index file serves every version of a crate before the pool asks again
    keys = sorted(seen, key=lambda k: (k[3], k[1], k[2]))
    records: dict[tuple, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 16))) as pool:
        futs = {pool.submit(check_component, seen[k], http, cache): k for k in keys}
        for f in concurrent.futures.as_completed(futs):
            records[futs[f]] = f.result()
    comps_out = []
    for k in keys:
        r = records[k]
        r["installers"] = sorted(named[k])
        comps_out.append(r)
        for p in r["problems"]:
            probs += [f"{inst}: {p}" for inst in r["installers"]]
    summary: dict = {}
    for r in comps_out:
        summary[r["result"]] = summary.get(r["result"], 0) + 1
    report = {"schema": SCHEMA, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "anonymous": True,
              "installers": sorted(offers), "summary": summary, "upstream_only": sorted({f"{r['name']} {r['version']}" for r in comps_out if r["upstream_only"]}),
              "components": comps_out, "not_enumerated": [{"id": k, "text": v} for k, v in sorted(limits.items())], "problems": probs}
    return report, probs


def _main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--offer", action="append", required=True, type=Path)
    c.add_argument("--report", required=True, type=Path)
    c.add_argument("--workers", type=int, default=8)
    a = ap.parse_args(argv)
    offers = {str(p): [p.read_text(encoding="utf-8")] for p in a.offer}
    report, probs = check_offers(offers, workers=a.workers)
    a.report.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    for p in probs:
        print(f"THIRD-PARTY SOURCE REFUSED: {p}", file=sys.stderr)
    print(f"{len(report['components'])} components: {report['summary']}; upstream-only copyleft: {len(report['upstream_only'])}; report {a.report}")
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(_main())
