#!/usr/bin/env python3
"""Stage the hosted exact-source copies the installers' SOURCE-OFFER.md name (owner ruling 2026-12-26: host exact copies). Standard library only.

  third_party_copies.py stage (--installer FILE | --offer LABEL=SOURCE-OFFER.md)... --out DIR --index INDEX.json [--merge]

Every copyleft or source-obligation component (MPL, LGPL, GPL, EPL, CPL, MS-RL ...) an offer lists is also named, with its file and digest, in the offer's
section-2 table "Exact source copies hosted with this version" (packaging/sbom/generate_source_offer.py). This tool downloads each of those files from
upstream, anonymously, and keeps it only if it is the exact file the offer names:

  * a crate: https://static.crates.io/crates/N/N-V.crate, whose sha256 is the checksum the offer gives (Cargo.lock's);
  * a PyPI sdist, or another pinned file (section 3: NSIS, WiX): the address the offer gives, whose sha256 is the one the offer gives;
  * an npm tarball: the registry tarball, whose integrity is the one the offer gives;
  * an Ubuntu source package: every file the archive publishes for that exact version (packaging/sbom/ubuntu_sources.py fetch_ubuntu: Launchpad's
    sha256 and each .dsc's checksums), each of which the offer must name.

The files are written to DIR under the release-asset names the offers give, and INDEX.json (schema redevops.linux-bundle-sources/1, the same index the
AppImage and snap Ubuntu sources use) lists them: Ubuntu copies as origin "ubuntu-archive" packages, every other copy as an origin "registry" package
(its registry, the components it is the source of, the installers by sha256). With --merge an existing index (the snap's or the AppImage's) gains the
copies, so its group still publishes exactly one source index; a package already there only gains the installers. `ubuntu_sources.py verify --online`
then checks every copy against the registry's own record (registry_problems), and release-publish puts the files on the GitHub Release next to the
installers, where scripts/release/source_gate.py (snap: required; other groups: opt-in this release, release_manifest.THIRD_PARTY_CHECK_REQUIRED)
refuses an installer whose hosted copy is missing or differs.

Anything that does not match refuses the whole run: there is no partial set of copies.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]


def _load(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


TP = _load("third_party_sources", HERE / "third_party_sources.py")
U = _load("ubuntu_sources", REPO_ROOT / "packaging" / "sbom" / "ubuntu_sources.py")


class Refused(Exception):
    pass


def offers_of(installers=(), offers=()) -> dict:
    """{label: {"sha256": installer sha256 or None, "texts": [SOURCE-OFFER.md texts]}}: from installers (opened as the source gate opens them) or from
    offer files given as LABEL=PATH."""
    out = {}
    if installers:
        gate = _load("source_gate", HERE / "source_gate.py")
        for p in installers:
            texts = gate.offer_texts(Path(p))
            if not texts:
                raise Refused(f"{Path(p).name}: {'could not be opened' if texts is None else 'has no SOURCE-OFFER.md'}")
            out[Path(p).name] = {"sha256": hashlib.sha256(Path(p).read_bytes()).hexdigest(), "texts": texts}
    for spec in offers:
        label, sep, path = spec.partition("=")
        if not sep or not label:
            raise Refused(f"--offer {spec!r}: give LABEL=PATH")
        out[label] = {"sha256": None, "texts": [Path(path).read_text(encoding="utf-8")]}
    return out


def wanted(offers: dict) -> dict:
    """{key: {kind, facts, comp, rows, labels, artifacts}}: each distinct hosted copy (an upstream file, or an Ubuntu source version) with the rows
    naming it, from every offer's hosted table, each matched to the component row it is the source of."""
    want: dict = {}
    for label, o in sorted(offers.items()):
        for text in o["texts"]:
            comps, probs, _ = TP.parse_offer(text)
            if probs:
                raise Refused(f"{label}: the source offer cannot be read: {probs[0]}")
            by_nv: dict = {}
            for c in comps:
                if c["section"] in (2, 3):
                    by_nv.setdefault((c["name"], c["version"]), []).append(c)
            for h in (c for c in comps if c["section"] == "hosted"):
                # one component listed in two groups (a crate in the launcher and in a wheel) is one source: as the checker, by address and digest
                cands = list({(x["url"], x.get("digest", "")): x for x in by_nv.get((h["name"], h["version"])) or []}.values())
                if len(cands) != 1:
                    raise Refused(f"{label}: the hosted copy {h['file']} is of {h['name']} {h['version']}, which the offer lists {len(cands)} times")
                c = cands[0]
                kind, facts, cprobs = TP.classify(c)
                if cprobs:
                    raise Refused(f"{label}: {cprobs[0]}")
                key = ("ubuntu", facts["source"], facts["version"]) if kind == "ubuntu" else (kind, c["url"])
                w = want.setdefault(key, {"kind": kind, "facts": facts, "comp": c, "rows": [], "labels": set(), "artifacts": set(), "names": set()})
                if kind != "ubuntu" and (c.get("digest") or "") != (w["comp"].get("digest") or ""):     # an Ubuntu row's cell is a note on the shipped file
                    raise Refused(f"{c['url']}: two offers give it different digests")
                w["rows"].append(h)
                w["labels"].add(label)
                w["names"].add(c["name"])
                if o["sha256"]:
                    w["artifacts"].add(o["sha256"])
    return want


def _download(http, url: str, dest: Path) -> tuple[str, str, int]:
    """(sha256, sha512 integrity, size) of the bytes served at url, written to dest."""
    def read(r):
        h256, h512, n = hashlib.sha256(), hashlib.sha512(), 0
        with open(dest, "wb") as fh:
            while chunk := r.read(1 << 20):
                n += len(chunk)
                if n > TP.MAX_DOWNLOAD:
                    raise Refused(f"{url}: larger than {TP.MAX_DOWNLOAD} bytes")
                h256.update(chunk)
                h512.update(chunk)
                fh.write(chunk)
        return h256.hexdigest(), "sha512-" + base64.b64encode(h512.digest()).decode(), n
    return http._do(url, read, timeout=TP.DOWNLOAD_TIMEOUT)


def _one(rows: list, label: str) -> dict:
    files = {(r["file"], r["digest"]) for r in rows}
    if len(files) != 1:
        raise Refused(f"{label}: the offers name {len(files)} different hosted files for it: {sorted(files)}")
    return rows[0]


def stage(offers: dict, out: Path, index: dict | None = None, http=None, fetch_ubuntu=None) -> dict:
    """Downloads and checks every hosted copy the offers name into out/, and returns the index (index: an existing one to add them to)."""
    http = http or TP.Http()
    fetch_ubuntu = fetch_ubuntu or U.fetch_ubuntu
    out.mkdir(parents=True, exist_ok=True)
    doc = index or {"schema": U.SCHEMA, "artifacts": [], "packages": []}
    if doc.get("schema") != U.SCHEMA:
        raise Refused(f"the index to add to is not a {U.SCHEMA} document")
    known = {(a.get("sha256"), a.get("name")) for a in doc.get("artifacts") or []}
    for label, o in sorted(offers.items()):
        if o["sha256"] and not any(s == o["sha256"] for s, _ in known):
            doc.setdefault("artifacts", []).append({"name": label, "sha256": o["sha256"], "kind": "installer"})
    for key, w in sorted(wanted(offers).items(), key=lambda kv: str(kv[0])):
        c, label = w["comp"], f"{w['comp']['name']} {w['comp']['version']}"
        if w["kind"] == "ubuntu":
            recs = fetch_ubuntu(w["facts"]["source"], w["facts"]["version"], out)
            have = {(r["asset"], r["sha256"]) for r in recs}
            named = {(r["file"], r["digest"].lower()) for r in w["rows"]}
            if named != have:
                raise Refused(f"{label}: the hosted files the offers name are not every file the archive publishes for "
                              f"{w['facts']['source']} {w['facts']['version']} (named {sorted(named - have)}, missing {sorted(have - named)})")
            pkg = {"source": w["facts"]["source"], "version": w["facts"]["version"], "origin": "ubuntu-archive", "binaries": [], "files": recs}
        else:
            h = _one(w["rows"], label)
            digest = h["digest"]
            if digest.lower() != (c.get("digest") or "").lower() and digest != c.get("digest"):
                raise Refused(f"{label}: the hosted copy's digest {digest[:24]} is not the one the offer's source row gives")
            if w["kind"] == "crate":
                n, v = w["facts"]["name"], w["facts"]["version"]
                url, name, registry, source = f"https://static.crates.io/crates/{n}/{n}-{v}.crate", f"{n}-{v}.crate", "crates.io", n
            elif w["kind"] == "pypi":
                url, name, registry, source = c["url"], w["facts"]["file"], "pypi", w["facts"]["project"]
            elif w["kind"] == "npm":
                url, name, registry, source = c["url"], c["url"].rsplit("/", 1)[-1], "npm", w["facts"]["name"]
            elif w["kind"] == "generic":
                url, name, registry, source = c["url"], h["file"], "url", c["name"]
            else:
                raise Refused(f"{label}: a hosted copy of a {w['kind']} source cannot be staged")
            if h["file"] != U.asset_name(name):
                raise Refused(f"{label}: the offer names the hosted file {h['file']}, not {U.asset_name(name)}")
            dest = out / h["file"]
            part = dest.with_name(dest.name + ".part")
            sha, integrity, size = _download(http, url, part)
            ok = integrity == digest if digest.startswith("sha512-") else sha == digest.lower()
            if not ok:
                part.unlink(missing_ok=True)
                raise Refused(f"{label}: the file served at {url} is not the exact source the offer names (digest)")
            if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() != sha:
                raise Refused(f"{dest.name}: two different files would have this asset name")
            part.replace(dest)
            f = {"name": name, "asset": dest.name, "sha256": sha, "size": size, "url": url}
            if registry == "npm":
                f["integrity"] = integrity
            pkg = {"source": source, "version": c["version"], "origin": "registry", "registry": registry, "licence": c.get("licence", ""),
                   "binaries": [], "files": [f]}
        pkg["components"] = sorted(w["names"])
        pkg["artifacts"] = sorted(w["artifacts"])
        same = next((p for p in doc["packages"] if (p.get("origin"), p.get("source"), p.get("version"), p.get("registry")) ==
                     (pkg["origin"], pkg["source"], pkg["version"], pkg.get("registry"))), None)
        if same is None:
            doc["packages"].append(pkg)
        else:
            if {(f["asset"], f["sha256"]) for f in same["files"]} != {(f["asset"], f["sha256"]) for f in pkg["files"]}:
                raise Refused(f"{pkg['source']} {pkg['version']}: the index already lists other files for it")
            same["artifacts"] = sorted(set(same.get("artifacts") or []) | set(pkg["artifacts"]))
            same["components"] = sorted(set(same.get("components") or []) | set(pkg["components"]))
    assets: dict = {}
    for p in doc["packages"]:
        for f in p["files"]:
            assets.setdefault(f["asset"], set()).add(f["sha256"])
    dup = sorted(a for a, s in assets.items() if len(s) > 1)
    if dup:
        raise Refused(f"asset names that would name two different files: {dup}")
    return doc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stage")
    s.add_argument("--installer", action="append", default=[], type=Path, help="an installer whose Licenses folder holds SOURCE-OFFER.md")
    s.add_argument("--offer", action="append", default=[], help="LABEL=PATH of a SOURCE-OFFER.md (no installer sha256 is recorded)")
    s.add_argument("--out", required=True, type=Path)
    s.add_argument("--index", required=True, type=Path)
    s.add_argument("--merge", action="store_true", help="add the copies to the index at --index (the group's Ubuntu source index)")
    a = ap.parse_args(argv)
    if not a.installer and not a.offer:
        ap.error("give at least one --installer or --offer")
    try:
        offers = offers_of(a.installer, a.offer)
        before = json.loads(a.index.read_text(encoding="utf-8")) if a.merge else None
        n_before = sum(len(p["files"]) for p in (before or {}).get("packages") or [])
        doc = stage(offers, a.out, before)
    except (Refused, U.Refused, TP.NotServed, OSError, ValueError, KeyError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    a.index.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    n = sum(len(p["files"]) for p in doc["packages"]) - n_before
    print(f"{a.index.name}: {n} hosted exact-source files added for {len(offers)} installer(s) in {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
