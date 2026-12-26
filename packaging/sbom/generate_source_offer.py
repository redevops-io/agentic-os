#!/usr/bin/env python3
"""Render the SOURCE-OFFER.md of one build from its SBOM, the pinned source references and the owner-approved texts.

  generate_source_offer.py --sbom packaging/dist/sbom-pass1/sbom.cdx.json --out packaging/notices/out/SOURCE-OFFER.md \
      [--platform macos|windows|linux] [--template packaging/SOURCE-OFFER.md] [--git-pins packaging/git-pins.json] \
      [--sources packaging/source-offer/third-party-sources.json] \
      [--installer-components packaging/source-offer/installer-components.json] \
      [--gate packaging/distribution-gate.json] [--build-manifest packaging/dist/build-manifest.json] \
      [--flavour default|mas] [--host-packages auto]

packaging/notices/build-licenses.sh runs it for every build and stage_licenses.py ships the file in the Licenses folder.

Wording: the only legal wording in the file is the owner-approved text of each `<!-- APPROVED:<slot> -->` marker, copied byte for
byte from docs/legal/approved/ (without its final newline) and only when its sha256 equals the slot_texts entry of a DECIDED
decision in the distribution gate. Everything else is generated fact. It never says a licence is cleared.

--host-packages auto (Linux builds, packaging/notices/build-licenses.sh): the GCC runtime libraries that PyInstaller copies from
the build machine are matched, by sha256 against the SBOM's archive-attribution.json, to the Ubuntu package that installed them
(dpkg), and its source package is named.

Exit codes: 0 written; 1 a shipped component has no source reference (so the offer cannot silently shrink), a component of a
copyleft or source-obligation licence family would be listed without a source, the agentic-os commit is unknown, or the Projects
UI bundle's source commit is not recorded as published (the incomplete text goes to <out>.partial, never to <out>); 3 an approved
text is missing or does not match the gate, or the output would still hold a bracketed placeholder or an unfilled marker (nothing
is written).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
from first_party import first_party_names  # noqa: E402  (packaging/tools/first_party.py: git-pins.json + agentic-os)

FIRST_PARTY = set(first_party_names())
FIRST_PARTY_APPS = {"launcher", "helper", "sidecar"}  # built from this repository at the commit in section 5
HERE = Path(__file__).resolve().parent.parent          # packaging/
ROOT = HERE.parent
AGENTIC_OS = "https://github.com/redevops-io/agentic-os"
TEMPLATE_ONLY = re.compile(r"<!-- TEMPLATE-ONLY:BEGIN.*?TEMPLATE-ONLY:END -->\n?", re.S)
APPROVED = re.compile(r"<!-- APPROVED:([A-Z0-9_.]+) -->")
NAMED_REPO = re.compile(r"https://github\.com/redevops-io/([A-Za-z0-9_.-]+) \(tag (v[0-9A-Za-z.+-]+)\)")
# SPDX ids / words of the licence families whose binary distribution carries a source or source-location obligation
# (scripts/release/third_party_sources.py has the same expression: tests/test_third_party_sources.py keeps them equal)
COPYLEFT = re.compile(r"\b(?:AGPL|LGPL|GPL|MPL|EPL|CPL|CDDL|MS-RL|EUPL|OSL)|Commons[- ]Clause|General Public License|Mozilla Public|Eclipse Public|Common Public", re.I)
HOSTED_HEADING = "Exact source copies hosted with this version"
HOSTED_NOTE = ("Owner ruling 2026-12-26: the exact source of every component in this file under a copyleft or source-obligation licence (MPL, LGPL, GPL, "
               "EPL, CPL, MS-RL and the like) is also hosted by this project, not only upstream. Each file below is attached, under the name given, to "
               f"the GitHub Release of this version ({AGENTIC_OS}/releases), and is byte-identical to the upstream file the rows above name: the same "
               "sha256 (an npm tarball: the same integrity; an Ubuntu source package: every file the Ubuntu archive publishes for that version, with "
               "the sha256 Launchpad records).")
GITHUB_TAG_ARCHIVE = re.compile(r"https://github\.com/[^/]+/(?P<repo>[^/]+)/archive/refs/tags/(?P<tag>[^/?#]+?)\.(?P<ext>tar\.gz|zip)$")


class Refused(Exception):
    pass


def props(c: dict) -> dict[str, str]:
    return {p["name"]: p["value"] for p in c.get("properties", [])}


def lic(c: dict) -> str:
    for l in c.get("licenses", []):
        if "expression" in l:
            return l["expression"]
        if "license" in l:
            return l["license"].get("id") or l["license"].get("name", "")
    return "none read"


def md_row(cells: list[str]) -> str:
    return "| " + " | ".join(str(x).replace("|", "\\|").replace("\n", " ") for x in cells) + " |"


def approved_text(slot: str, gate: dict, root: Path) -> str:
    """The exact bytes of the approved text of `slot`, refused unless a DECIDED gate entry names it with a matching sha256."""
    for d in gate.get("decisions", []):
        ent = (d.get("slot_texts") or {}).get(slot)
        if not ent:
            continue
        if d.get("status") != "DECIDED":
            raise Refused(f"{slot}: the gate entry {d.get('id')} that carries its text is not DECIDED")
        p = root / ent["file"]
        if not p.is_file():
            raise Refused(f"{slot}: approved text {ent['file']} is missing")
        raw = p.read_bytes()
        if hashlib.sha256(raw).hexdigest() != ent["sha256"]:
            raise Refused(f"{slot}: {ent['file']} does not match the sha256 in the distribution gate ({d.get('id')})")
        return raw.decode("utf-8").rstrip("\n")
    raise Refused(f"{slot}: no DECIDED gate entry carries an approved text for this slot")


GCC_PACKAGES = {"libstdc++.so.6": "libstdc++6", "libgcc_s.so.1": "libgcc-s1"}   # soname -> Ubuntu binary package


def asset_name(name: str) -> str:
    """The release-asset name of a hosted file (packaging/sbom/ubuntu_sources.py asset_name: GitHub renames other characters)."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def ubuntu_files(source: str, version: str) -> list[dict]:
    """[{name, sha256, ...}] of an exact Ubuntu source version, from Launchpad's publishing record (anonymous; network)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ubuntu_sources  # noqa: E402  (imported here: only Linux offers with host packages need it)
    return ubuntu_sources.launchpad_files(source, version)


def hosted_rows(name: str, version: str, licence: str, s: dict, ubuntu=None) -> tuple[list[list[str]], str | None]:
    """The rows naming the hosted copy of one copyleft component's exact source (file name on the release, digest), or why none can be named.
    The file is the upstream file itself (scripts/release/third_party_copies.py downloads and checks it): a crate as crates.io names it, a PyPI
    sdist, an npm tarball or another pinned file by the last part of its address, an Ubuntu source package as every file the archive publishes."""
    url = s.get("url") or ""
    digest = s.get("sha256") or s.get("integrity") or ""
    if s.get("type") == "ubuntu-source-package":
        m = re.fullmatch(r"https://launchpad\.net/ubuntu/\+source/([^/]+)/([^/]+)", url)
        if not m:
            return [], f"no Ubuntu source package address ({url})"
        try:
            files = (ubuntu or ubuntu_files)(m.group(1), m.group(2))
        except Exception as e:                                          # noqa: BLE001  (network or archive: the offer is not finished)
            return [], f"the Ubuntu archive's files of {m.group(1)} {m.group(2)} could not be read ({type(e).__name__}: {e})"
        return [[name, version, licence, asset_name(f["name"]), f["sha256"]] for f in files], None
    if not digest:
        return [], "no digest of its exact source file is recorded, so no hosted copy can be named"
    if s.get("type") == "crate" or re.match(r"https://(?:crates\.io/api/v1/crates|static\.crates\.io/crates)/", url):
        m = re.search(r"/crates/([A-Za-z0-9_-]+)/(?:\1-)?([^/]+?)(?:/download|\.crate)$", url)
        return ([[name, version, licence, asset_name(f"{m.group(1)}-{m.group(2)}.crate"), digest]], None) if m else ([], f"not a crate address ({url})")
    if not re.fullmatch(r"https://\S+", url):
        return [], f"no https address of its exact source file ({url or 'none'})"
    g = GITHUB_TAG_ARCHIVE.match(url)
    leaf = f"{g['repo']}-{g['tag']}.{g['ext']}" if g else urllib.parse.unquote(url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1])
    return [[name, version, licence, asset_name(leaf), digest]], None


def host_package_sources(sbom_path: Path, comps: list[dict]) -> dict[str, dict]:
    """For each GCC runtime component: the Ubuntu package of the build machine whose file has the same sha256 as the copy in the
    archive (archive-attribution.json next to the SBOM), with its source package and version. Components that cannot be matched
    are left out (and stay unresolved)."""
    out: dict[str, dict] = {}
    att_path = sbom_path.parent / "archive-attribution.json"
    if not shutil.which("dpkg-query") or not att_path.is_file():
        print(f"host packages: {'no dpkg-query on this machine' if not shutil.which('dpkg-query') else f'no {att_path}'}; "
              "the GCC runtime libraries cannot be matched to a package", file=sys.stderr)
        return out
    att = json.loads(att_path.read_text(encoding="utf-8")).get("entries", {})
    for c in comps:
        key = props(c).get("redevops:key", "")
        if not key.startswith("gcc-runtime:"):
            continue
        soname = key.split(":", 1)[1]
        want = next((e.get("sha256") for e in att.values() if e.get("component") == key), None)
        pkgs = [GCC_PACKAGES[soname]] if soname in GCC_PACKAGES else []
        for pkg in pkgs:
            arch = subprocess.run(["dpkg", "--print-architecture"], capture_output=True, text=True, encoding="utf-8").stdout.strip()
            spec = f"{pkg}:{arch}" if arch else pkg
            q = subprocess.run(["dpkg-query", "-W", "-f", "${Package}\t${Version}\t${source:Package}\t${source:Version}\t${Architecture}\n", spec],
                               capture_output=True, text=True, encoding="utf-8")
            files = subprocess.run(["dpkg-query", "-L", spec], capture_output=True, text=True, encoding="utf-8")
            if q.returncode or files.returncode or not q.stdout.strip():
                continue
            name, ver, src, srcver, arch = q.stdout.strip().splitlines()[0].split("\t")
            for f in files.stdout.splitlines():
                if os.path.basename(f) == soname and os.path.exists(f):
                    h = hashlib.sha256(Path(os.path.realpath(f)).read_bytes()).hexdigest()
                    if not want or h != want:
                        print(f"host packages: {f} (package {name} {ver}) is not the file in the archive ({key}): "
                              f"sha256 {h[:16]}... vs {str(want)[:16]}...", file=sys.stderr)
                    if want and h == want:
                        out[key] = {"package": name, "version": ver, "arch": arch, "source": src or name, "source_version": srcver or ver,
                                    "sha256": h}
                        break
    return out


def approved_text_facts(offer: str, comps: list[dict], pins: dict) -> list[str]:
    """Facts that set the tags named in the approved text beside the first-party packages this build contains."""
    shipped = {}
    for c in comps:
        key = props(c).get("redevops:key", "")
        if key.startswith("pypi:") and key.split(":", 1)[1] in FIRST_PARTY:
            shipped[key.split(":", 1)[1]] = c.get("version", "")
    by_repo = {p["url"].rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]: p for p in pins.values()}
    named = {repo: tag for repo, tag in NAMED_REPO.findall(offer)}
    out = []
    for repo, tag in sorted(named.items()):
        pin = by_repo.get(repo)
        name = pin["name"] if pin else repo
        if name not in shipped:
            out.append(f"- The text above names {repo} (tag {tag}). This build does not contain {name}.")
        elif pin and pin["tag"] != tag:
            out.append(f"- The text above names {repo} (tag {tag}). This build contains {name} {shipped[name]}, built from tag "
                       f"{pin['tag']} (commit `{pin['commit']}`); its source is at that tag (section 1).")
    for name in sorted(shipped):
        pin = pins.get(name)
        if name == "agentic-os" or not pin:
            continue
        repo = pin["url"].rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]
        if repo not in named:
            out.append(f"- This build also contains {name} {shipped[name]} from {pin['url'].removesuffix('.git')}, built from tag "
                       f"{pin['tag']} (commit `{pin['commit']}`); see section 1.")
    if out:
        out.insert(0, "Versions in this build:")
        out.insert(1, "")
    return out


def render(a, bom: dict, root: Path, here: Path, ubuntu=None) -> tuple[str, list[str], int]:
    pins = {p["name"]: p for p in json.loads(Path(a.git_pins).read_text(encoding="utf-8"))["dependencies"]}
    srcs = json.loads(Path(a.sources).read_text(encoding="utf-8"))["components"]
    inst = json.loads(Path(a.installer_components).read_text(encoding="utf-8"))
    gate = json.loads(Path(a.gate).read_text(encoding="utf-8"))
    manifest = json.loads(Path(a.build_manifest).read_text(encoding="utf-8")) if a.build_manifest and Path(a.build_manifest).exists() else {}
    identity = json.loads((here / "identity.json").read_text(encoding="utf-8")) if (here / "identity.json").exists() else {}
    comps = bom["components"]
    missing: list[str] = []
    problems: list[str] = []

    # --- build identity ---------------------------------------------------------------------
    meta_props = {p["name"]: p["value"] for p in bom["metadata"].get("component", {}).get("properties", [])}
    src = manifest.get("source", {})
    line = dict(identity.get("r0prime") or {})
    if a.flavour == "mas":      # the Mac App Store app names itself as its App Store record does (tauri.mas.conf.json)
        mas = json.loads((root / "deploy" / "launcher" / "src-tauri" / "tauri.mas.conf.json").read_text(encoding="utf-8"))
        line["product_name"], line["bundle_identifier"] = mas["productName"], mas["identifier"]
    product = f"{line.get('product_name', 'Agentic Apps')} {line.get('version', '')}".strip()
    commit = meta_props.get("redevops:source-commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        problems.append("the SBOM does not name the agentic-os source commit (metadata property redevops:source-commit)")
        commit = "unknown"
    ident = [f"- product: {product}" + (f", release line `{identity['release_line']}`" if identity.get("release_line") else "")
             + (f", bundle identifier `{line['bundle_identifier']}`" if line.get("bundle_identifier") else "")]
    if a.platform:
        ident.append(f"- platform: {a.platform}")
    ident += [f"- agentic-os source commit: `{commit}` (tree `{meta_props.get('redevops:source-tree', 'unknown')}`)",
              f"- component list: {len(comps)} components of the CycloneDX SBOM with sha256 `{hashlib.sha256(Path(a.sbom).read_bytes()).hexdigest()}`, "
              f"the SBOM that THIRD_PARTY_NOTICES.txt in this folder names in its header"]
    if src.get("dirty_files"):
        ident.append(f"- WARNING: the build tree had {src['dirty_files']} uncommitted/untracked files: the commit above does not fully describe the build")
    tc = manifest.get("toolchain", {})
    for k in ("rustc", "cargo", "tauri_cli", "uv"):
        if tc.get(k):
            ident.append(f"- {k}: {str(tc[k]).splitlines()[0]}")
    py = tc.get("python_sidecar") or {}
    if py:
        ident.append(f"- build interpreter: CPython {py.get('version')} ({py.get('source')}); executable sha256 `{py.get('executable_sha256')}`")
    rn = manifest.get("runner", {}).get("env", {})
    if rn.get("ImageVersion"):
        ident.append(f"- runner image: {rn.get('ImageOS')} version {rn['ImageVersion']}")

    # --- first-party --------------------------------------------------------------------------
    fp = ["| component | declared licence | repository | tag | tag object | commit | obtain |", "|---|---|---|---|---|---|---|"]
    for c in comps:
        p = props(c)
        key = p.get("redevops:key", "")
        if not key.startswith("pypi:") or key.split(":", 1)[1] not in FIRST_PARTY:
            continue
        n = key.split(":", 1)[1]
        if n == "agentic-os":
            fc = p.get("redevops:git-commit", commit)
            fp.append(md_row([f"agentic-os {c.get('version')} (control plane, sidecar entry script, Tauri launcher, agent helper, packaging)",
                              lic(c), AGENTIC_OS, "-", "-", f"`{fc}`", f"`git clone {AGENTIC_OS} && git checkout {fc}`"]))
        else:
            pin = pins.get(n, {})
            url = pin.get("url", "?")
            fp.append(md_row([f"{n} {c.get('version')}", lic(c), url.removesuffix(".git"), pin.get("tag", "?"), f"`{pin.get('tag_object', '?')}`",
                              f"`{pin.get('commit', '?')}`", f"`git clone {url} && git checkout {pin.get('commit', '?')}`"]))
    if any(props(c).get("redevops:key") == "ui-bundle" for c in comps):
        ui_rec_path = here / "ui-bundle-source.json"
        u = json.loads(ui_rec_path.read_text(encoding="utf-8")) if ui_rec_path.exists() else {}
        if not u.get("source_commit_published"):
            problems.append("the Projects UI bundle's source commit is not recorded as published (packaging/ui-bundle-source.json)")
        else:
            obtain = (f"`git clone {u['repository']} && git checkout {u['source_commit']}`; npm lock git blob `{u['package_lock_git_blob'][:8]}`; "
                      f"rebuild: `{'` then `'.join(u['build']['commands'])}` (node {u['build'].get('node', '?')}, npm {u['build'].get('npm', '?')})")
            fp.append(md_row(["Projects UI bundle (agentic_os/projects_ui, minified JavaScript + CSS)", "see agentic-os", u["repository"],
                              "-", "-", f"`{u['source_commit']}`", obtain]))
    if any(props(c).get("redevops:key") == "licenses-folder" for c in comps):
        fp.append(md_row(["Licenses folder (product licence files, THIRD_PARTY_NOTICES.txt, this file)", "n/a (licence and notice texts)", AGENTIC_OS,
                          "-", "-", "same commit as agentic-os", "generated by packaging/notices from the SBOM; texts are in the repository and `packaging/notices/texts`"]))
    tail = []
    for key, where in (("launcher", "`deploy/launcher/`"), ("helper", "`deploy/mcp-helper/`")):
        comp = next((c for c in comps if props(c).get("redevops:key") == key), None)
        if comp:
            tail.append(f"- {comp['name']} {comp.get('version', '')}: in the agentic-os repository under {where}, same commit.")
    if tail:
        fp += ["", "Built from the agentic-os commit above:", ""] + tail

    # --- third party --------------------------------------------------------------------------
    groups: dict[str, list[list[str]]] = {"Python (PyPI) distributions": [], "JavaScript (UI bundle)": [], "Native libraries and runtimes": [], "Rust crates (launcher)": [],
                                          "Rust crates statically linked into Python wheels (upstream-declared)": []}
    nosrc: list[str] = []
    hosted: list[list[str]] = []
    host = host_package_sources(Path(a.sbom), comps) if a.host_packages == "auto" else {}
    for c in sorted(comps, key=lambda c: (c["name"].lower(), c.get("version", ""))):
        p = props(c)
        key = p.get("redevops:key", "")
        if c.get("scope") == "excluded" or c["type"] == "platform":
            continue
        if c["type"] == "application":
            if key not in FIRST_PARTY_APPS:
                problems.append(f"{key or c['name']}: an application-type component that is not one of {sorted(FIRST_PARTY_APPS)} needs a source row")
            continue
        if key.startswith("pypi:") and key.split(":", 1)[1] in FIRST_PARTY:
            continue
        if key in ("ui-bundle", "licenses-folder") or key.startswith("asset:"):
            continue
        ent = srcs.get(key) or srcs.get(c.get("purl", ""))
        if key in host:
            hp = host[key]
            ent = {"source": {"type": "ubuntu-source-package", "url": f"https://launchpad.net/ubuntu/+source/{hp['source']}/{hp['source_version']}",
                              "sha256": "", "note": f"Ubuntu source package {hp['source']} {hp['source_version']}; the shipped file is byte-identical "
                                                     f"(sha256 {hp['sha256'][:16]}...) to the one in the build machine's package {hp['package']} "
                                                     f"{hp['version']} ({hp['arch']})"}}
        if key.startswith("npm:") and not c.get("version"):
            ent = {"unresolved": "version unknown: neither the bundle nor the UI's package-lock.json names it, so its source cannot be named"}
        elif key.startswith("npm:") and ent is not None and ent.get("version") != c.get("version"):
            ent = None      # a reference collected for another version of the package is not this one's source
        elif key.startswith("npm:") and ent is not None and p.get("redevops:npm-resolved") and (
                ent.get("source", {}).get("url") != p["redevops:npm-resolved"] or ent.get("source", {}).get("integrity") != p.get("redevops:npm-integrity")):
            problems.append(f"{key}: packaging/source-offer/third-party-sources.json names another tarball or integrity than the UI's package-lock.json")
        if ent is None and key.startswith("npm:") and c.get("version") and p.get("redevops:npm-resolved") and p.get("redevops:npm-integrity"):
            # the UI's package-lock.json (packaging/sbom/analyze.py) names the registry tarball and integrity of that exact version
            ent = {"version": c["version"], "source": {"type": "npm-tarball", "url": p["redevops:npm-resolved"], "integrity": p["redevops:npm-integrity"]}}
        if ent is None and c.get("version") and (key.startswith("cargo:") or key.startswith("embedded:") and (c.get("purl") or "").startswith("pkg:cargo/")):
            # a crate's source is the crates.io package of that exact version; the checksum is the one Cargo.lock (or the
            # wheel's embedded SBOM) records, carried on the SBOM component
            h = next((x["content"] for x in c.get("hashes", []) if x.get("alg") == "SHA-256"), "")
            ent = {"source": {"type": "crate", "url": f"https://crates.io/api/v1/crates/{c['name']}/{c['version']}/download", "sha256": h,
                              "note": "" if h else "no checksum recorded in the SBOM"}}
        if ent is None:
            missing.append(key or c["name"])
            continue
        if "unresolved" in ent or ent.get("source", {}).get("type") in ("none", None):
            if COPYLEFT.search(lic(c) + " " + p.get("redevops:licence-note", "")):
                problems.append(f"{c['name']} belongs to a copyleft or source-obligation licence family and has no source reference")
            nosrc.append(f"- {c['name']} {c.get('version') or '(version unknown)'} ({lic(c)}): " + (ent.get("unresolved") or ent["source"].get("note", "")))
            continue
        s = ent["source"]
        ref = s.get("url") or s.get("project_url", "")
        h = s.get("sha256") or s.get("integrity") or s.get("sha1") or ""
        row = [c["name"], c.get("version") or (host[key]["version"] if key in host else ""), lic(c) if lic(c) != "none read" or key not in host
               else "GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file)",
               ref, h or ("not recorded" if not s.get("note") else s["note"])]
        if key.startswith("pypi:") or key in ("certifi-bundle", "pyinstaller-runtime"):
            g = "Python (PyPI) distributions"
        elif key.startswith("npm:"):
            g = "JavaScript (UI bundle)"
        elif key.startswith("embedded:") and (c.get("purl") or "").startswith("pkg:cargo/"):
            g = "Rust crates statically linked into Python wheels (upstream-declared)"
        elif key.startswith("cargo:"):
            g = "Rust crates (launcher)"
        else:
            g = "Native libraries and runtimes"
        groups[g].append(row)
        if COPYLEFT.search(row[2]):         # the licence cell, the text the checker decides on (scripts/release/third_party_sources.py)
            rows, why = hosted_rows(row[0], row[1], row[2], s, ubuntu)
            hosted += rows
            if why:
                problems.append(f"{c['name']} {row[1]}: a copyleft component whose hosted exact-source copy cannot be named: {why}")
    tp: list[str] = []
    for g, rows in groups.items():
        if not rows:
            continue
        tp += [f"### {g} ({len(rows)})", "", md_row(["component", "version", "declared licence", "source", "sha256 / integrity"]), "|---|---|---|---|---|"]
        tp += [md_row(r) for r in rows]
        tp.append("")

    # --- parts the installer tools add (per platform) ------------------------------------------
    plat = inst.get("platforms", {}).get(a.platform or "", {})
    want_tauri = inst.get("tauri_cli")
    toolchain = (here / "toolchain.env").read_text(encoding="utf-8") if (here / "toolchain.env").exists() else ""
    m = re.search(r"^TAURI_CLI_VERSION=(\S+)", toolchain, re.M)
    if plat.get("components") and m and want_tauri and m.group(1) != want_tauri:
        problems.append(f"packaging/source-offer/installer-components.json describes tauri-cli {want_tauri}, packaging/toolchain.env pins {m.group(1)}")
    ins: list[str] = []
    if plat.get("components"):
        ins += [md_row(["component", "version", "declared licence", "in", "source", "sha256", "evidence"]), "|---|---|---|---|---|---|---|"]
        ins += [md_row([x["name"], x["version"], x["declared"], x["in"], x["source"], x.get("sha256", ""), x["evidence"]]) for x in plat["components"]]
        for x in plat["components"]:
            # scripts/release/third_party_sources.py checks this exact address and digest before the installer is published
            if not re.fullmatch(r"https://\S+", x["source"]) or not re.fullmatch(r"[0-9a-f]{64}", x.get("sha256", "")):
                problems.append(f"installer-components.json: {x['name']} needs one https source address and the sha256 of the file served there")
        for x in plat["components"]:
            if COPYLEFT.search(x["declared"]):
                rows, why = hosted_rows(x["name"], x["version"], x["declared"], {"url": x["source"], "sha256": x.get("sha256", "")}, ubuntu)
                hosted += rows
                if why:
                    problems.append(f"installer-components.json: {x['name']} {x['version']}: a copyleft part whose hosted exact-source copy cannot be named: {why}")
    if hosted:
        seen: set = set()
        hosted = [r for r in hosted if not (tuple(r) in seen or seen.add(tuple(r)))]
        names: dict = {}
        for r in hosted:
            names.setdefault(r[3], set()).add(r[4])
        for n, ds in sorted(names.items()):
            if len(ds) > 1:
                problems.append(f"two different hosted files would have the release-asset name {n}")
        tp += [f"### {HOSTED_HEADING} ({len(hosted)})", "", HOSTED_NOTE, "",
               md_row(["component", "version", "licence", "hosted file", "sha256 / integrity"]), "|---|---|---|---|---|"]
        tp += [md_row(r) for r in hosted]
        tp.append("")
    for x in plat.get("not_listed", []):
        nosrc.append(f"- {x}")
    # the SBOM's own statements of what it cannot list (the declared-licence and hashing notes are not about coverage)
    lims = [(q["name"].split(":", 2)[2], q["value"]) for q in bom.get("metadata", {}).get("properties", [])
            if q.get("name", "").startswith("redevops:limitation:")]
    lims = [(k, v) for k, v in lims if k not in ("L-HASH", "L-LICENCE")]
    if lims:
        nosrc += ["", "The SBOM of this build records these limits on what it lists; parts they describe may be shipped without a row in this file:", ""]
        nosrc += [f"- {k}: {v}" for k, v in sorted(lims)]
    if not ins:
        ins = ["(none listed here; see section 4)"] if plat.get("not_listed") else ["(none)"]

    text = TEMPLATE_ONLY.sub("", Path(a.template).read_text(encoding="utf-8"))
    for slot in sorted(set(APPROVED.findall(text))):
        text = text.replace(f"<!-- APPROVED:{slot} -->", approved_text(slot, gate, root))
    offer = approved_text("LEGAL.SOURCE_OFFER", gate, root)
    rebuild = "`./packaging/macos/build-mas.sh`" if a.flavour == "mas" else "`./packaging/build-all.sh`"
    for marker, body in (("product", [product]), ("commit", [commit]), ("rebuild", [rebuild]), ("approved-text-facts", approved_text_facts(offer, comps, pins)), ("build-inputs", ident),
                         ("first-party", fp), ("third-party", tp), ("installer", ins), ("no-source", nosrc or ["(none)"])):
        text = text.replace(f"<!-- GENERATED:{marker} -->", "\n".join(body))
    text = re.sub(r"\n{3,}", "\n\n", text)
    for slot in sorted(set(APPROVED.findall(TEMPLATE_ONLY.sub("", Path(a.template).read_text(encoding="utf-8"))))):
        if approved_text(slot, gate, root) not in text:
            raise Refused(f"{slot}: the approved text is not intact in the rendered file")
    left = re.findall(r"<!-- (?:GENERATED|APPROVED|TEMPLATE-ONLY)[^>]*-->|\[(?:OWNER|COUNSEL)[^\]]*\]", text)
    if left:
        raise Refused("the rendered file still holds " + ", ".join(sorted(set(left))))
    stats = sum(len(r) for r in groups.values())
    return text, missing + [f"PROBLEM: {p}" for p in problems], stats


def copyleft_components(bom: dict) -> list[dict]:
    """The SBOM components whose declared licence, or licence note, belongs to a family with a source or source-location
    obligation (any alternative of an OR-expression counts): tests/test_source_offer_shipped.py checks that SOURCE-OFFER.md
    lists each one."""
    return [c for c in bom["components"] if c.get("scope") != "excluded"
            and COPYLEFT.search(lic(c) + " " + props(c).get("redevops:licence-note", ""))]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sbom", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--platform", choices=("macos", "windows", "linux"))
    ap.add_argument("--template", default=str(HERE / "SOURCE-OFFER.md"))
    ap.add_argument("--git-pins", default=str(HERE / "git-pins.json"))
    ap.add_argument("--sources", default=str(HERE / "source-offer" / "third-party-sources.json"))
    ap.add_argument("--installer-components", default=str(HERE / "source-offer" / "installer-components.json"))
    ap.add_argument("--gate", default=str(HERE / "distribution-gate.json"))
    ap.add_argument("--build-manifest")
    ap.add_argument("--flavour", choices=("default", "mas"), default="default", help="mas: the Mac App Store app (its own name and build command)")
    ap.add_argument("--host-packages", choices=("none", "auto"), default="none",
                    help="auto: name the Ubuntu source package of the GCC runtime libraries copied from this build machine (Linux)")
    a = ap.parse_args(argv)
    bom = json.loads(Path(a.sbom).read_text(encoding="utf-8"))
    try:
        text, missing, nrefs = render(a, bom, ROOT, HERE)
    except Refused as e:
        print(f"REFUSED: {e}; no SOURCE-OFFER.md written", file=sys.stderr)
        Path(a.out).unlink(missing_ok=True)
        return 3
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(out.name + ".partial")
    partial.unlink(missing_ok=True)
    out.unlink(missing_ok=True)
    (partial if missing else out).write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {partial if missing else out}: {nrefs} third-party source references")
    if missing:
        probs = [m for m in missing if m.startswith("PROBLEM: ")]
        keys = sorted({m for m in missing if not m.startswith("PROBLEM: ")})
        for p in probs:
            print(p)
        if keys:
            print("NO source-reference entry for: " + ", ".join(keys[:20]) + (" ..." if len(keys) > 20 else ""))
            print("run packaging/tools/collect_source_refs.py to refresh packaging/source-offer/third-party-sources.json")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
