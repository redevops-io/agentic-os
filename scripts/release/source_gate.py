#!/usr/bin/env python3
"""The release gate for source availability, exact versions and licence notices (owner ruling 2026-12-25: mandatory for every distribution). Standard
library only; release_manifest.py calls it, and so does snap-railsapps.yml before a Snap Store upload.

Every installer, of every platform group:
  * is opened (fail closed: a container that cannot be opened refuses the publication), and each Licenses folder in it (a folder holding
    THIRD_PARTY_NOTICES.txt) must hold SOURCE-OFFER.md (not only SOURCE-OFFER.md.partial, what the generator writes when a source is missing),
    THIRD_PARTY_NOTICES.txt and NOTICES_MISSING.json listing NO component without its licence text; SOURCE-OFFER.md must name the group's
    source commit (the exact version the offer points at).
Every AppImage and snap group (they bundle Ubuntu packages) also carries, as files of the release:
  * per installer, its operating-system inventory (role source-inventory, packaging/sbom/linux_bundle_inventory.py) of exactly that installer's
    sha256, with no problem (every file attributed; every package with exact version, source package and version, and its notice inside);
  * one source index (role source-index, packaging/sbom/ubuntu_sources.py) naming every source package the inventories need;
  * every file of that index (role source), with the index's asset name, sha256 and size: the exact corresponding source next to the installers.
Before a Snap Store upload, to ANY channel (snap-sources-published; there is no upload path without it, tests/test_snap_upload_paths_gated.py):
  * all of the above for the exact bytes about to be uploaded, read from the published (not draft) release of the public repository, and every
    first-party address each snap's SOURCE-OFFER.md gives (`git clone <url> && git checkout <commit>`) works as written without credentials (an
    anonymous clone holds that commit), the snap's own build commit among them;
  * every third-party component the offers name has its source at the exact version where the offer says (scripts/release/third_party_sources.py:
    PyPI, crates.io, npm, runtime tarballs, Ubuntu sources; a component named without a source refuses), and (owner ruling 2026-12-26) every
    copyleft component's exact source is also hosted: the offer names the copy (file and digest) and the release carries a file with that sha256.
    release_manifest.py source_problems runs it for the other installer groups with --third-party-check (opt-in this release; required from the
    next, release_manifest.THIRD_PARTY_CHECK_REQUIRED).
A missing or unreachable source refuses the publication: nothing is distributed first and backfilled later.

Files of role source are upstream's own bytes (verified_sha256s: Launchpad's published sha256 for that exact source version, or the pinned runtime
sources). They hold upstream maintainers' addresses and test keys that are not ours, so the privacy scan does not read them; everything we generate
(inventories, the index, manifests, notes) is still scanned.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
BUNDLE_GROUPS = ("linux-appimage", "snap")
#: groups whose installers are not files of the GitHub Release (release_manifest.INSTALLERS_ELSEWHERE)
INSTALLERS_ELSEWHERE = ("snap",)
#: a file with one of these suffixes is an installer, whatever role the manifest gives it
INSTALLER_SUFFIXES = (".dmg", ".msi", ".exe", ".deb", ".appimage", ".snap", ".rpm", ".pkg", ".msix")
SOURCE_ROLES = ("source-inventory", "source-index", "source")
LICENSES_MARKER = "THIRD_PARTY_NOTICES.txt"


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


INV = _load("linux_bundle_inventory", REPO_ROOT / "packaging" / "sbom" / "linux_bundle_inventory.py")
SRC = _load("ubuntu_sources", REPO_ROOT / "packaging" / "sbom" / "ubuntu_sources.py")
PRIVACY = _load("privacy_scan", HERE / "privacy_scan.py")
TP = _load("third_party_sources", HERE / "third_party_sources.py")


def asset_of(a: dict) -> str:
    return a.get("asset") or str(a.get("file", "")).replace(" ", ".")


# ── opening an installer ────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _deb_data(path: Path, out: Path) -> Path | None:
    data = path.read_bytes()
    if data[:8] != b"!<arch>\n":
        return None
    i = 8
    while i + 60 <= len(data):
        name = data[i:i + 16].decode("ascii", "replace").strip().rstrip("/")
        size = int(data[i + 48:i + 58].decode("ascii", "replace").strip() or 0)
        blob = data[i + 60:i + 60 + size]
        i += 60 + size + (size & 1)
        if not name.startswith("data.tar"):
            continue
        if name.endswith(".zst"):
            exe = shutil.which("zstd") or shutil.which("unzstd")
            if not exe:
                return None
            blob = subprocess.run([exe, "-dc"], input=blob, capture_output=True, check=True).stdout
        tmp = out.parent / "data.tar"
        tmp.write_bytes(blob)
        with tarfile.open(tmp, mode="r:*") as t:
            t.extractall(out, filter="data")
        tmp.unlink()
        return out
    return None


def unpack(installer: Path, work: Path) -> Path | None:
    """The installer's files under work/, or None when it cannot be opened. The installer is never written beside (the privacy scan's opener writes
    a squashfs next to its input, so it gets a link in work/, not the staged file)."""
    work.mkdir(parents=True, exist_ok=True)
    out = work / "x"
    out.mkdir()
    leaf = installer.name.lower()
    try:
        if leaf.endswith(".deb"):
            return _deb_data(installer, out)
        src_dir = work / "in"
        src_dir.mkdir()
        link = src_dir / installer.name
        link.symlink_to(installer.resolve())
        return PRIVACY.extract_installer(link, out, leaf, installer.read_bytes(), [])
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError):
        return None


def licences_problems(installer: Path, commit: str | None) -> list[str]:
    """The Licenses folder(s) of one installer: SOURCE-OFFER.md, THIRD_PARTY_NOTICES.txt, NOTICES_MISSING.json empty, the offer naming `commit`."""
    label = installer.name
    with tempfile.TemporaryDirectory(prefix="source-gate-") as td:
        root = unpack(installer, Path(td))
        if root is None:
            return [f"{label}: could not be opened, so its source offer and notices cannot be checked (the gate fails closed)"]
        dirs = sorted({Path(dp) for dp, _dn, fn in os.walk(root) if LICENSES_MARKER in fn})
        if not dirs:
            return [f"{label}: no Licenses folder (no {LICENSES_MARKER}) inside"]
        out = []
        for d in dirs:
            where = f"{label}: {d.relative_to(root).as_posix() or '.'}"
            offer = d / "SOURCE-OFFER.md"
            if (d / "SOURCE-OFFER.md.partial").exists():
                out.append(f"{where}: SOURCE-OFFER.md.partial ships: the source offer was incomplete when the build made it")
            if not offer.is_file():
                out.append(f"{where}: no SOURCE-OFFER.md")
            elif commit and commit not in offer.read_text(encoding="utf-8", errors="replace"):
                out.append(f"{where}: SOURCE-OFFER.md does not name the group's source commit {commit[:12]}")
            missing = d / "NOTICES_MISSING.json"
            try:
                listed = json.loads(missing.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                out.append(f"{where}: no readable NOTICES_MISSING.json")
                continue
            if not isinstance(listed, list):
                out.append(f"{where}: NOTICES_MISSING.json is not a list")
            elif listed:
                names = sorted({f"{m.get('name')} {m.get('version') or ''}".strip() for m in listed if isinstance(m, dict)})
                out.append(f"{where}: {len(listed)} components ship without their licence text: {', '.join(names[:8])}{' ...' if len(names) > 8 else ''}")
        return out


# ── an inventory is checked against the installer itself ────────────────────────────────────────────────────────────────────────────

def _entry_key(e: dict) -> tuple:
    return (e.get("path"), e.get("type"), e.get("sha256") if e.get("type") == "file" else e.get("target"))


def consistency_problems(inv: dict) -> list[str]:
    """The inventory agrees with itself: every file attributed to a package is in that package's file list and the reverse, every package a file is
    attributed to is listed, and the unresolved list is exactly the unresolved files (an inventory edited to leave a package out does not pass)."""
    out = []
    files = [f for f in inv.get("files") or [] if isinstance(f, dict)]
    paths = [f.get("path") for f in files]
    dup = sorted({p for p in paths if paths.count(p) > 1})
    if dup:
        out.append(f"the inventory lists {len(dup)} paths twice: {', '.join(map(str, dup[:5]))}")
    pkgs = {(p.get("package"), p.get("architecture")): set(p.get("files") or []) for p in inv.get("packages") or []}
    by_pkg: dict = {}
    for f in files:
        if f.get("origin") == "package":
            by_pkg.setdefault((f.get("package"), f.get("architecture")), set()).add(f.get("path"))
    for k in sorted(set(by_pkg) | set(pkgs), key=str):
        if k not in pkgs:
            out.append(f"{k[0]} ({k[1]}): files are attributed to it but it is not among the inventory's packages")
        elif by_pkg.get(k, set()) != pkgs[k]:
            out.append(f"{k[0]} ({k[1]}): its file list is not the files attributed to it")
    unresolved = sorted(f.get("path") for f in files if f.get("origin") == "unresolved")
    if unresolved != sorted(inv.get("unresolved") or []):
        out.append("the unresolved list is not the files the inventory leaves unattributed")
    return out


def completeness_problems(installer: Path, inv: dict) -> list[str]:
    """Opens the AppImage or snap (unsquashfs) and walks it as the inventory's scan did (linux_bundle_inventory.walk): the inventory lists exactly its
    files, with the same paths, types, and sha256 of regular files (link targets of links). Fails closed when it cannot be opened."""
    label = installer.name
    kind = (inv.get("artifact") or {}).get("kind")
    if kind not in ("appimage", "snap"):
        return [f"{label}: the inventory names kind {kind!r}, not appimage or snap"]
    with tempfile.TemporaryDirectory(prefix="source-gate-walk-") as td:
        root = Path(td) / "root"
        try:
            offset = INV.runtime_facts(installer)["offset"] if kind == "appimage" else 0
            INV.unsquash(installer, offset, root)
            walked = INV.walk(root)
        except (INV.Refused, OSError, ValueError) as e:
            return [f"{label}: could not be opened to check its inventory against its files ({e}); the gate fails closed"]
    have = {_entry_key(e) for e in walked}
    listed = {_entry_key(f) for f in inv.get("files") or [] if isinstance(f, dict)}
    out = []
    missing = sorted(have - listed, key=str)
    extra = sorted(listed - have, key=str)
    if missing:
        out.append(f"{label}: {len(missing)} files are in the installer but not (or not with these bytes) in its inventory: "
                   f"{', '.join(str(m[0]) for m in missing[:5])}{' ...' if len(missing) > 5 else ''}")
    if extra:
        out.append(f"{label}: {len(extra)} inventory entries are not in the installer: {', '.join(str(m[0]) for m in extra[:5])}{' ...' if len(extra) > 5 else ''}")
    return out + [f"{label}: {p}" for p in consistency_problems(inv)]


# ── the AppImage and snap groups' inventories and sources ───────────────────────────────────────────────────────────────────────────

def installer_suffix_problems(name: str, g: dict) -> list[str]:
    """A file named like an installer is published only as an installer, with an installer's records (no installer rides along as evidence or a source)."""
    out = []
    for a in g.get("artifacts") or []:
        if not isinstance(a, dict) or a.get("role") == "installer":
            continue
        for label in dict.fromkeys((str(a.get("file", "")), asset_of(a))):    # the file name and the name it is published under
            if label.lower().endswith(INSTALLER_SUFFIXES):
                out.append(f"{name}/{label}: named like an installer but its role is {a.get('role')!r}: an installer is published only with role installer")
    return out


def roles_problems(name: str, g: dict) -> list[str]:
    """Without the files: the group names the inventories, the index and the sources at all."""
    if name not in BUNDLE_GROUPS:
        return []
    arts = [a for a in g.get("artifacts") or [] if isinstance(a, dict)]
    n_inst = sum(a.get("role") == "installer" for a in arts)
    n_inv = sum(a.get("role") == "source-inventory" for a in arts)
    n_idx = sum(a.get("role") == "source-index" for a in arts)
    n_src = sum(a.get("role") == "source" for a in arts)
    out = []
    if n_inv != n_inst:
        out.append(f"{name}: {n_inst} installers and {n_inv} source inventories: each installer needs the inventory of what it bundles")
    if n_idx != 1:
        out.append(f"{name}: {n_idx} source indexes; the group carries one (the exact source packages of all its installers)")
    if not n_src:
        out.append(f"{name}: no source files: the exact corresponding source of the bundled packages is published with the installers")
    return out


def bundle_problems(name: str, g: dict, files: Path, tools: dict | None = None) -> list[str]:
    """With the files (staged under their asset names): inventories bound to the installers' sha256, without problems; the index covering them;
    every index file a role source artifact of the group with the index's asset name, sha256 and size, and nothing else of role source."""
    if name not in BUNDLE_GROUPS:
        return []
    tools = tools or INV.load_tools()
    arts = [a for a in g.get("artifacts") or [] if isinstance(a, dict)]
    installers = {a.get("sha256"): a for a in arts if a.get("role") == "installer"}
    out, invs = [], []
    for a in arts:
        if a.get("role") != "source-inventory":
            continue
        try:
            inv = json.loads((files / asset_of(a)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out.append(f"{name}/{asset_of(a)}: the source inventory cannot be read")
            continue
        sha = (inv.get("artifact") or {}).get("sha256")
        if sha not in installers:
            out.append(f"{name}/{asset_of(a)}: an inventory of {str(sha)[:12]}, which is not an installer of the group")
        out += [f"{name}/{asset_of(a)}: {p}" for p in INV.problems(inv, tools)]
        invs.append(inv)
    bound = [(i.get("artifact") or {}).get("sha256") for i in invs]
    for sha, a in installers.items():
        if bound.count(sha) != 1:
            out.append(f"{name}/{asset_of(a)}: {bound.count(sha)} source inventories of this installer; exactly one is needed")
        elif name not in INSTALLERS_ELSEWHERE:
            # a snap is not staged here (it goes to the Snap Store); snap_sources_published checks it before the upload
            p = files / asset_of(a)
            out += completeness_problems(p, invs[bound.index(sha)]) if p.is_file() else [f"{name}/{asset_of(a)}: not staged, so its inventory cannot be checked against it"]
    idx_arts = [a for a in arts if a.get("role") == "source-index"]
    if len(idx_arts) != 1:
        return out + [f"{name}: {len(idx_arts)} source indexes; exactly one is needed"]
    try:
        index = json.loads((files / asset_of(idx_arts[0])).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out + [f"{name}/{asset_of(idx_arts[0])}: the source index cannot be read"]
    out += [f"{name}: {p}" for p in SRC.verify(index, files, invs)]
    listed = {f["asset"]: f for p in index.get("packages") or [] for f in p.get("files") or []}
    sources = {asset_of(a): a for a in arts if a.get("role") == "source"}
    for asset, f in sorted(listed.items()):
        a = sources.get(asset)
        if a is None:
            out.append(f"{name}: {asset} (source of {f.get('name')}) is not a source file of the group in the manifest")
        elif (a.get("sha256"), a.get("size")) != (f["sha256"], f["size"]):
            out.append(f"{name}: {asset}: the manifest's sha256 or size is not the index's")
    for asset in sorted(set(sources) - set(listed)):
        out.append(f"{name}: {asset} has role source but is not in the source index")
    return out


def copies_problems(name: str, g: dict, files: Path) -> list[str]:
    """A group without an Ubuntu source index (not an AppImage or snap group) that carries hosted exact-source copies (owner ruling 2026-12-26,
    scripts/release/third_party_copies.py): at most one source index, every file of it a role source artifact of the group with the index's asset
    name, sha256 and size (and its bytes those), and no other role source file. A group with neither carries no copies (the third-party check,
    when on, refuses the installers whose offers name copies that are not there)."""
    if name in BUNDLE_GROUPS:
        return []
    arts = [a for a in g.get("artifacts") or [] if isinstance(a, dict)]
    idx = [a for a in arts if a.get("role") == "source-index"]
    sources = {asset_of(a): a for a in arts if a.get("role") == "source"}
    if not idx and not sources:
        return []
    if len(idx) != 1:
        return [f"{name}: {len(idx)} source indexes for its {len(sources)} source files; exactly one is needed"]
    try:
        index = json.loads((files / asset_of(idx[0])).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"{name}/{asset_of(idx[0])}: the source index cannot be read"]
    out = [f"{name}: {p}" for p in SRC.verify(index, files)]
    listed = {f["asset"]: f for p in index.get("packages") or [] for f in p.get("files") or []}
    for asset, f in sorted(listed.items()):
        a = sources.get(asset)
        if a is None:
            out.append(f"{name}: {asset} (source of {f.get('name')}) is not a source file of the group in the manifest")
        elif (a.get("sha256"), a.get("size")) != (f["sha256"], f["size"]):
            out.append(f"{name}: {asset}: the manifest's sha256 or size is not the index's")
    for asset in sorted(set(sources) - set(listed)):
        out.append(f"{name}: {asset} has role source but is not in the source index")
    return out


def verbatim_assets(doc: dict, groups: list, staged: Path, online: bool = True, get_json=None, archive=None, aside: Path | None = None) -> tuple[list, list]:
    """(names, problems): the staged files of role source of these groups whose bytes are verified as upstream's own; any problem means none is
    skipped by the privacy scan (the caller refuses). aside: where `release_manifest.py existing --set-aside` moved the source files the release already
    carries with the same digest; such a file, there with the manifest's sha256 and no longer staged, is not uploaded, so it is neither listed nor refused."""
    names, probs, ok = [], [], set()
    kw = {k: v for k, v in (("get_json", get_json), ("archive", archive)) if v is not None}
    for n in groups:
        g = doc["groups"][n]
        idx = [a for a in g.get("artifacts") or [] if a.get("role") == "source-index"]
        srcs = [a for a in g.get("artifacts") or [] if a.get("role") == "source"]
        if not srcs:
            continue
        if len(idx) != 1:
            probs.append(f"{n}: source files without exactly one source index")
            continue
        index = json.loads((staged / asset_of(idx[0])).read_text(encoding="utf-8"))
        if online:
            good, bad = SRC.verified_sha256s(index, directory=staged, **kw)
            probs += [f"{n}: {p}" for p in bad]
            ok |= good
        for a in srcs:
            p = staged / asset_of(a)
            q = aside / asset_of(a) if aside is not None else None
            if not p.exists() and q is not None and q.is_file() and not q.is_symlink() and INV.sha256_file(q) == a["sha256"]:
                continue                                         # already on the release with these bytes; not part of this upload
            if not p.is_file() or INV.sha256_file(p) != a["sha256"]:
                probs.append(f"{n}/{asset_of(a)}: not staged with the manifest's sha256")
            elif a["sha256"] not in ok:
                probs.append(f"{n}/{asset_of(a)}: not verified as upstream's own bytes")
            else:
                names.append(asset_of(a))
    return sorted(set(names)), probs


def verbatim_in_directory(directory: Path, online: bool = True, get_json=None, archive=None) -> tuple[list, list]:
    """For a whole downloaded release: the files whose sha256 a source index in the same directory lists AND whose source package is verified as
    upstream's own bytes. The index files themselves are not among them (they are ours, and scanned)."""
    kw = {k: v for k, v in (("get_json", get_json), ("archive", archive)) if v is not None}
    ok, probs = set(), []
    for p in sorted(directory.iterdir()):
        if not p.name.endswith("-sources-index.json") or not p.is_file():
            continue
        try:
            index = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            probs.append(f"{p.name}: not JSON")
            continue
        good, bad = SRC.verified_sha256s(index, directory=directory, **kw) if online else (set(), ["not checked online"])
        ok |= good
        probs += [f"{p.name}: {b}" for b in bad]
    names = [p.name for p in sorted(directory.iterdir()) if p.is_file() and not p.name.endswith(".json") and INV.sha256_file(p) in ok]
    return names, probs


# ── before a Snap Store upload ──────────────────────────────────────────────────────────────────────────────────────────────────────

GITHUB_API = "https://api.github.com"
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_TAG = re.compile(r"[A-Za-z0-9._-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
#: what a source offer gives as the address of first-party corresponding source: `git clone <url> && git checkout <commit>`
_CLONE = re.compile(r"git clone (\S+?) && git checkout ([^`\s;]+)")
_HTTPS_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/[A-Za-z0-9_./~-]+")


def _github_json(url: str):
    """GET a GitHub REST API document (api.github.com only, https; a redirect anywhere else is refused before it is followed, so the token never
    leaves the host). GH_TOKEN, when set, only raises the rate limit."""
    import urllib.request
    if not url.startswith(GITHUB_API + "/"):
        raise ValueError(f"not a GitHub API address: {url}")

    class _StayOnHost(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            if not newurl.startswith(GITHUB_API + "/"):
                raise ValueError(f"{url} redirected off api.github.com to {newurl}")
            return super().redirect_request(req, fp, code, msg, hdrs, newurl)

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "source-gate", "X-GitHub-Api-Version": "2022-11-28"}
    if os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    with urllib.request.build_opener(_StayOnHost).open(urllib.request.Request(url, headers=headers), timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def _anonymous_clone_has(url: str, shas: list[str]) -> dict[str, str | None]:
    """What the offer tells the public to do, done without credentials: a plain clone of `url` (every branch and tag, commits only) and, for each
    sha, whether that clone holds it as a commit. {sha: None if it does, else the problem}. A private or missing repository, a commit that is only
    in a fork, or one on a deleted branch fails here as it would for the reader of the offer."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GH_", "GITHUB_TOKEN"))}
    env.update({"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false", "SSH_ASKPASS": "/bin/false", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull})
    base = ["git", "-c", "credential.helper=", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]
    with tempfile.TemporaryDirectory(prefix="source-gate-clone-") as td:
        try:
            r = subprocess.run(base + ["clone", "--quiet", "--bare", "--filter=tree:0", "--", url, f"{td}/r"], env=env, capture_output=True,
                               text=True, timeout=1800)
        except (OSError, subprocess.TimeoutExpired) as e:
            return {s: f"`git clone {url}` could not be run ({type(e).__name__}: {e})" for s in shas}
        if r.returncode:
            return {s: f"`git clone {url}` fails without credentials ({(r.stderr or '').strip()[-200:]})" for s in shas}
        # the commits its branches and tags reach, listed from the clone itself: asking for one object (cat-file) would make the partial clone
        # fetch it lazily from the server by its id, which GitHub answers for a commit of any fork, so that would prove nothing
        q = subprocess.run(base + ["-C", f"{td}/r", "rev-list", "--all"], env=env, capture_output=True, text=True)
        if q.returncode:
            return {s: f"the clone of {url} could not be listed ({(q.stderr or '').strip()[-200:]})" for s in shas}
        reached = set(q.stdout.split())
        return {s: None if s in reached else f"a plain clone of {url} does not contain commit {s} (no branch or tag reaches it)" for s in shas}


def licences_texts(installer: Path) -> tuple[list[str] | None, list[str] | None]:
    """(every SOURCE-OFFER.md, every THIRD_PARTY_NOTICES.txt) of the installer's Licenses folders, or (None, None) when it cannot be opened."""
    with tempfile.TemporaryDirectory(prefix="source-gate-offer-") as td:
        root = unpack(installer, Path(td))
        if root is None:
            return None, None
        dirs = [Path(dp) for dp, _dn, fn in sorted(os.walk(root)) if LICENSES_MARKER in fn]
        return ([(d / "SOURCE-OFFER.md").read_text(encoding="utf-8", errors="replace") for d in dirs if (d / "SOURCE-OFFER.md").is_file()],
                [(d / LICENSES_MARKER).read_text(encoding="utf-8", errors="replace") for d in dirs])


def offer_texts(installer: Path) -> list[str] | None:
    """The text of every SOURCE-OFFER.md in the installer's Licenses folders, or None when it cannot be opened."""
    return licences_texts(installer)[0]


def public_source_problems(release: dict, repository: str, tag: str, commit: str, offers: dict, get_json=None, clone_has=None) -> list[str]:
    """The sources are where the snap says they are, and that place is public (owner ruling 2026-12-25, extended to every public channel):
      * the GitHub Release is the published (not draft) release `tag` of `repository`, and `repository` is public (GitHub API): its assets are the
        source files snap_sources_published matched;
      * every first-party address each snap's SOURCE-OFFER.md gives (`git clone <url> && git checkout <commit>`) works as written for anyone: an
        anonymous clone of <url> holds <commit> (clone_has), and the offer gives `repository` at `commit` (the commit the snaps were built from)
        among them. A `git clone` the gate cannot read as exactly that form refuses too, so a row cannot slip past by its spelling.
    offers: {snap name: [SOURCE-OFFER.md texts] or None (could not be opened)}. get_json(url) reads the GitHub REST API and clone_has(url, shas)
    does the clone (tests inject both)."""
    get_json = get_json or _github_json
    clone_has = clone_has or _anonymous_clone_has
    out: list[str] = []
    if not _REPO.fullmatch(repository or ""):
        return [f"repository {repository!r} is not owner/name"]
    if not _TAG.fullmatch(tag or ""):
        return [f"release tag {tag!r}: letters, digits, dot, dash and underscore only"]
    if not _SHA.fullmatch(commit or ""):
        return [f"source commit {commit!r} is not a full commit id: the exact source cannot be named without it"]
    if release.get("draft") is not False:
        out.append(f"release {tag} is a draft (or the API does not say it is not): a draft is not public, so its files are not published sources")
    if release.get("tag_name") != tag or release.get("html_url") != f"https://github.com/{repository}/releases/tag/{tag}":
        out.append(f"the release read is not {repository}'s release {tag} (tag_name {release.get('tag_name')!r}, html_url {release.get('html_url')!r})")
    try:
        doc = get_json(f"{GITHUB_API}/repos/{repository}")
        if not (isinstance(doc, dict) and doc.get("private") is False and str(doc.get("full_name", "")).lower() == repository.lower()):
            out.append(f"{repository} is not a public GitHub repository, so its release files are not published sources")
    except Exception as e:                    # 404, network, JSON: fail closed
        out.append(f"{repository} could not be read as a public GitHub repository ({type(e).__name__}: {e})")
    own = {f"https://github.com/{repository}".lower(), f"https://github.com/{repository}.git".lower()}
    wanted: dict[str, set] = {}
    named_by: dict[str, list] = {}
    for snap, texts in sorted(offers.items()):
        if texts is None:
            out.append(f"{snap}: could not be opened, so the source addresses it gives cannot be checked (the gate fails closed)")
            continue
        if not texts:
            out.append(f"{snap}: no SOURCE-OFFER.md, so it gives no source address")
            continue
        for text in texts:
            pairs = _CLONE.findall(text)
            if len(pairs) != text.count("git clone"):
                out.append(f"{snap}: the source offer has {text.count('git clone')} `git clone` instructions and only {len(pairs)} read as "
                           "`git clone <url> && git checkout <commit>`: every first-party address is checked, so none may be spelled otherwise")
            has_own = False
            for url, sha in sorted(set(pairs)):
                if not _SHA.fullmatch(sha):
                    out.append(f"{snap}: the source offer gives {url} at {sha!r}, not a full commit id: that is not an exact version")
                    continue
                if not _HTTPS_URL.fullmatch(url):
                    out.append(f"{snap}: the source offer gives {url!r} at {sha[:12]}, not a plain https address anyone can clone")
                    continue
                wanted.setdefault(url, set()).add(sha)
                named_by.setdefault(f"{url} {sha}", []).append(snap)
                has_own |= url.lower().rstrip("/") in own and sha == commit
            if not has_own:
                out.append(f"{snap}: the source offer does not give `git clone https://github.com/{repository} && git checkout {commit}`, the commit the "
                           "snap was built from")
    for url, shas in sorted(wanted.items()):
        for sha, prob in sorted(clone_has(url, sorted(shas)).items()):
            if prob is not None:
                for snap in sorted(set(named_by[f"{url} {sha}"])):
                    out.append(f"{snap}: the source offer gives {url} at {sha[:12]}, but {prob}")
    return out


def third_party_problems(offers: dict, report: Path | None = None, http=None, hosted_assets: set | None = None, notices: dict | None = None) -> list[str]:
    """Every third-party component the installers' SOURCE-OFFER.md name has its source at the exact version, where the offer says (anonymous,
    bounded; scripts/release/third_party_sources.py); every copyleft component's hosted exact-source copy (owner ruling 2026-12-26) is named and is
    among hosted_assets (sha256 values of the release's files, or of the files staged for it); every Microsoft redistributable names its exact
    version and has its notice in notices ({installer name: [THIRD_PARTY_NOTICES.txt texts]}). offers: {installer name: [texts] or None}. The JSON
    report is written whatever the outcome."""
    rep: dict = {"schema": TP.SCHEMA, "problems": ["the third-party check did not finish"]}
    try:
        rep, probs = TP.check_offers(offers, http=http, hosted_assets=hosted_assets, notices=notices)
        return probs
    except Exception as e:                                               # noqa: BLE001  (refused, and the report says why)
        rep["problems"] = [f"the third-party source check could not complete ({type(e).__name__}: {e})"]
        return list(rep["problems"])
    finally:
        if report is not None:
            report.write_text(json.dumps(rep, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def snap_sources_published(release: dict, snaps: list, assets_dir: Path, commit: str | None, tools: dict | None = None, *, repository: str, tag: str,
                           get_json=None, clone_has=None, third_party_report: Path | None = None, http=None) -> list[str]:
    """The GitHub Release (gh api .../releases/tags/T) already carries, as assets whose API digest is their sha256, the inventory of each snap about
    to be uploaded, the snap source index and every file it lists; each inventory passes; each snap's Licenses folder passes licences_problems; and
    public_source_problems: that release is the published release `tag` of the public `repository`, and every first-party source address the snaps'
    offers give works without credentials. assets_dir holds the inventories and the index downloaded from that release."""
    tools = tools or INV.load_tools()
    if not isinstance(release, dict) or not release.get("assets"):
        return ["the GitHub Release has no assets: the snap's sources are published there first (release-publish, group snap)"]
    texts = {s.name: licences_texts(s) for s in snaps}
    offers = {n: t[0] for n, t in texts.items()}
    digests = {}
    for a in release["assets"]:
        d = str(a.get("digest") or "")
        if d.startswith("sha256:"):
            digests[d[7:]] = a
    pub = public_source_problems(release, repository, tag, commit or "", offers, get_json, clone_has)
    # required for the snap: each copyleft component's hosted exact-source copy is an asset of this release with the digest the offer names
    pub += third_party_problems(offers, third_party_report, http, hosted_assets=set(digests), notices={n: t[1] or [] for n, t in texts.items()})
    out, invs = [], []
    for p in sorted(assets_dir.glob("snap-inventory-*.json")):
        sha = INV.sha256_file(p)
        if sha not in digests:
            out.append(f"{p.name}: not an asset of the release with this sha256 (or the API gives no digest)")
            continue
        invs.append((p.name, json.loads(p.read_text(encoding="utf-8"))))
    index_path = assets_dir / "snap-sources-index.json"
    if not index_path.is_file():
        return out + ["snap-sources-index.json: not downloaded from the release"]
    if INV.sha256_file(index_path) not in digests:
        out.append("snap-sources-index.json: not an asset of the release with this sha256")
    index = json.loads(index_path.read_text(encoding="utf-8"))
    if index.get("schema") != SRC.SCHEMA:
        return out + ["snap-sources-index.json: not a source index"]
    for p in index.get("packages") or []:
        for f in p.get("files") or []:
            a = digests.get(f["sha256"])
            if a is None or a.get("size") != f["size"]:
                out.append(f"{f['asset']} ({p['source']} {p['version']}): not an asset of the release with the index's sha256 and size")
    by_src = {(p["source"], p["version"]): p for p in index.get("packages") or []}
    for snap in snaps:
        sha = INV.sha256_file(snap)
        mine = [inv for _, inv in invs if (inv.get("artifact") or {}).get("sha256") == sha]
        if len(mine) != 1:
            out.append(f"{snap.name}: {len(mine)} published inventories of this snap's sha256 {sha[:12]}; exactly one is needed")
            continue
        out += [f"{snap.name}: {pr}" for pr in INV.problems(mine[0], tools, sha)]
        out += completeness_problems(snap, mine[0])
        for s in INV.sources_of(mine[0]):
            p = by_src.get((s["source"], s["version"]))
            if p is None or sha not in p.get("artifacts", []):
                out.append(f"{snap.name}: its source {s['source']} {s['version']} is not in the published index for this snap")
        out += licences_problems(snap, commit)
    return out + pub


def _main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snap-sources-published")
    s.add_argument("--release-json", required=True, type=Path)
    s.add_argument("--snaps", required=True, type=Path)
    s.add_argument("--assets-dir", required=True, type=Path)
    s.add_argument("--commit", required=True, help="the full commit the snaps were built from (their source offers must give it)")
    s.add_argument("--repository", required=True, help="owner/name of the public repository whose release carries the sources")
    s.add_argument("--release-tag", required=True, help="the tag of that published release")
    s.add_argument("--third-party-report", type=Path, help="write the JSON report of every third-party source checked (written on refusal too)")
    s.add_argument("--gated-out", type=Path, help="on success only: write `sha256  name` of every snap that passed, the list the upload step uploads")
    v = sub.add_parser("verbatim-in-directory")
    v.add_argument("--dir", required=True, type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "snap-sources-published":
        snaps = sorted(a.snaps.glob("*.snap"))
        before = {p.name: INV.sha256_file(p) for p in snaps}
        probs = ["no .snap to check"] if not snaps else snap_sources_published(json.loads(a.release_json.read_text(encoding="utf-8")), snaps, a.assets_dir,
                                                                                  a.commit, repository=a.repository, tag=a.release_tag,
                                                                                  third_party_report=a.third_party_report)
        if not probs and ({p.name for p in sorted(a.snaps.glob("*.snap"))} != set(before) or any(INV.sha256_file(p) != before[p.name] for p in snaps)):
            probs = ["the snaps changed while they were being checked"]
        for p in probs:
            print(f"SNAP SOURCES REFUSED: {p}", file=sys.stderr)
        if probs:
            return 1
        if a.gated_out:
            a.gated_out.write_text("".join(f"{before[p.name]}  {p.name}\n" for p in snaps), encoding="utf-8")
        print(f"snap sources published: {', '.join(p.name for p in snaps)}")
        return 0
    names, probs = verbatim_in_directory(a.dir)
    for p in probs:
        print(f"VERBATIM SOURCES REFUSED: {p}", file=sys.stderr)
    if probs:
        return 1
    for n in names:
        print(n)
    return 0


if __name__ == "__main__":
    sys.exit(_main())
