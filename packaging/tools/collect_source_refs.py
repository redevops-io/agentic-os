#!/usr/bin/env python3
"""Collect the corresponding-source references of the THIRD-PARTY components of an SBOM (online).

  collect_source_refs.py --sbom packaging/dist/sbom/sbom.cdx.json --out packaging/source-offer/third-party-sources.json

For every required component that is not first-party: PyPI sdist URL + sha256 (PyPI JSON API), crates.io
download URL + the Cargo.lock/embedded-SBOM checksum, npm tarball URL + registry integrity, CPython and
OpenSSL release tarballs (the sha256 is computed by downloading, or taken from the wheel's embedded SBOM),
and an explicit `no_source: reason` where none is available (Microsoft redistributable DLLs). Entries that
cannot be resolved are written with `unresolved: reason`, never guessed. The output is the generator input
of packaging/sbom/generate_source_offer.py; it is committed so that the offer can be re-rendered offline.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

UA = {"User-Agent": "redevops-source-offer-collector"}
sys.path.insert(0, str(Path(__file__).resolve().parent))
from first_party import first_party_names  # noqa: E402  (git-pins.json + agentic-os)

FIRST_PARTY = set(first_party_names())


def get_json(url: str):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return json.load(r)


def sha256_url(url: str) -> str:
    h = hashlib.sha256()
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=300) as r:
        for chunk in iter(lambda: r.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def props(c: dict) -> dict[str, str]:
    return {p["name"]: p["value"] for p in c.get("properties", [])}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sbom", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--existing", help="previous output: entries are reused, only missing ones are fetched")
    ap.add_argument("--no-download", action="store_true", help="do not download release tarballs to hash them")
    a = ap.parse_args()
    bom = json.loads(Path(a.sbom).read_text(encoding="utf-8"))
    prev = json.loads(Path(a.existing).read_text(encoding="utf-8"))["components"] if a.existing and Path(a.existing).exists() else {}
    out: dict[str, dict] = dict(prev)
    for c in bom["components"]:
        pr = props(c)
        key, name, ver, purl = pr.get("redevops:key", ""), c.get("name"), c.get("version"), c.get("purl", "")
        if c.get("scope") == "excluded" or c["type"] in ("platform", "application", "data") and not key.startswith(("certifi", "npm:")):
            continue
        if key.startswith("pypi:") and key.split(":", 1)[1] in FIRST_PARTY:
            continue
        ident = key or purl
        if ident in out and not out[ident].get("unresolved"):
            continue
        ent: dict = {"name": name, "version": ver, "purl": purl}
        try:
            if key.startswith("pypi:") or key == "certifi-bundle" or key == "pyinstaller-runtime":
                dist = (purl.split("pkg:pypi/")[1].split("@")[0]) if "pkg:pypi/" in purl else None
                if dist:
                    d = get_json(f"https://pypi.org/pypi/{dist}/{ver}/json")
                    sd = next((u for u in d["urls"] if u["packagetype"] == "sdist"), None)
                    ent["source"] = ({"type": "sdist", "url": sd["url"], "sha256": sd["digests"]["sha256"]} if sd else
                                     {"type": "none-on-pypi", "note": "no sdist published for this version", "project_url": f"https://pypi.org/project/{dist}/{ver}/"})
                    ent["upstream"] = (d["info"].get("project_urls") or {}).get("Source") or (d["info"].get("project_urls") or {}).get("Homepage") or d["info"].get("home_page")
            elif key.startswith("embedded:") and purl.startswith("pkg:generic/openssl@"):
                # the OpenSSL C library a wheel vendors (cryptography's embedded SBOM): its source is OpenSSL's release tarball, not a crate
                url = f"https://github.com/openssl/openssl/releases/download/openssl-{ver}/openssl-{ver}.tar.gz"
                h = next((x["content"] for x in c.get("hashes", []) if x["alg"] == "SHA-256"), None)
                ent["source"] = {"type": "release-tarball", "url": url, "sha256": h or (None if a.no_download else sha256_url(url))}
            elif key.startswith("embedded:") and not (purl or "").startswith("pkg:cargo/"):
                ent["unresolved"] = f"declared by a wheel's embedded SBOM as {purl}, which is not a crate: its source is not named"
            elif key.startswith(("cargo:", "embedded:")):
                n = name
                h = next((x["content"] for x in c.get("hashes", []) if x["alg"] == "SHA-256"), None)
                ent["source"] = {"type": "crate", "url": f"https://crates.io/api/v1/crates/{n}/{ver}/download", "sha256": h,
                                 "note": "" if h else "no checksum in the SBOM source (embedded upstream SBOM without hashes): record from crates.io"}
            elif key.startswith("npm:"):
                lock_url, lock_int = pr.get("redevops:npm-resolved"), pr.get("redevops:npm-integrity")
                if not ver:
                    ent["unresolved"] = "version unknown: neither the bundle nor the UI's package-lock.json names it, so the source package cannot be named"
                else:
                    d = get_json(f"https://registry.npmjs.org/{name}/{ver}")
                    ent["source"] = {"type": "npm-tarball", "url": d["dist"]["tarball"], "integrity": d["dist"].get("integrity"), "sha1": d["dist"].get("shasum")}
                    if lock_url and (lock_url != d["dist"]["tarball"] or lock_int != d["dist"].get("integrity")):
                        del ent["source"]
                        ent["unresolved"] = (f"the UI's package-lock.json names {lock_url} ({lock_int}), the npm registry {d['dist']['tarball']} "
                                             f"({d['dist'].get('integrity')}) for {name} {ver}")
            elif key == "cpython":
                url = f"https://www.python.org/ftp/python/{ver}/Python-{ver}.tgz"
                ent["source"] = {"type": "release-tarball", "url": url, "sha256": None if a.no_download else sha256_url(url)}
            elif key.startswith("openssl:"):
                url = f"https://github.com/openssl/openssl/releases/download/openssl-{ver}/openssl-{ver}.tar.gz"
                h = next((x["content"] for x in c.get("hashes", []) if x["alg"] == "SHA-256"), None)
                ent["source"] = {"type": "release-tarball", "url": url, "sha256": h or (None if a.no_download else sha256_url(url))}
            elif key.startswith("ms-") or "ms-dll" in key or key == "ms-apiset":
                ent["source"] = {"type": "none", "note": "Microsoft proprietary redistributable, distributed under Microsoft's redistribution terms (its notice is in THIRD_PARTY_NOTICES.txt); binary-only: Microsoft publishes no source, so no source is offered (owner ruling 2026-12-26)"}
            elif key.startswith("gcc-runtime:"):
                ent["unresolved"] = ("GCC runtime library (GPL-3.0 with the GCC Runtime Library Exception) that the Linux sidecar build copies from "
                                     "the build machine's Ubuntu packages; the GCC package version is not read from the shipped file, so the "
                                     "matching source package is not named")
            elif key.startswith("libffi"):
                ent["unresolved"] = "libffi version not discoverable from the shipped library; source cannot be named"
            elif key.startswith("sqlite:"):
                from_file = "VS_FIXEDFILEINFO" in pr.get("redevops:evidence", "")     # packaging/sbom/analyze.py read it from the shipped file
                ent["unresolved"] = ("SQLite is in the public domain and every release is published by the SQLite project (https://www.sqlite.org/); "
                                     + (f"version {ver} is read from the shipped file's version resource"
                                        + (" and the file's SQLITE_SOURCE_ID is recorded in the SBOM" if pr.get("redevops:source-id") else "")
                                        + ", but the release archive URL is not resolved here" if ver and from_file else
                                        f"version {ver} comes from a facts file, not from the shipped file, and the release archive URL is not resolved here"
                                        if ver else "the version of the shipped file is not read from it (CPython's copy carries no version resource)")
                                     + ", so the matching source is not named")
            else:
                continue
        except (urllib.error.URLError, KeyError, ValueError, StopIteration) as e:
            ent["unresolved"] = f"lookup failed: {e}"
        if "source" not in ent and "unresolved" not in ent:
            ent["unresolved"] = "no rule produced a source for this component"
        out[ident] = ent
        print(f"  {ident}: {'unresolved: ' + ent['unresolved'] if 'unresolved' in ent else ent['source']['type']}")
    Path(a.out).write_text(json.dumps({"_comment": "Generator input for packaging/sbom/generate_source_offer.py; collected by packaging/tools/collect_source_refs.py. Entries marked unresolved are NOT sources.",
                                       "components": dict(sorted(out.items()))}, indent=1) + "\n", encoding="utf-8")
    print(f"{len(out)} entries -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
