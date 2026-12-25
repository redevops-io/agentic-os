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
    first-party address each snap's SOURCE-OFFER.md gives (`git clone <url> && git checkout <commit>`) is a commit of a public GitHub repository,
    the snap's own build commit among them. A missing or unreachable source refuses the upload: nothing is distributed first and backfilled later.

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
            good, bad = SRC.verified_sha256s(index, **kw)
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
        good, bad = SRC.verified_sha256s(index, **kw) if online else (set(), ["not checked online"])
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
_GITHUB_REPO_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")


def _github_json(url: str):
    """GET a GitHub REST API document (api.github.com only, https). GH_TOKEN, when set, only raises the rate limit: the workflow's token cannot read
    another repository that is private, and a public one answers either way, so a private repository fails here as it would for the public."""
    import urllib.parse
    import urllib.request
    if not url.startswith(GITHUB_API + "/"):
        raise ValueError(f"not a GitHub API address: {url}")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "source-gate", "X-GitHub-Api-Version": "2022-11-28"}
    if os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
        if urllib.parse.urlparse(r.geturl()).hostname != "api.github.com":
            raise ValueError(f"{url} redirected off api.github.com")
        return json.loads(r.read().decode("utf-8"))


def offer_texts(installer: Path) -> list[str] | None:
    """The text of every SOURCE-OFFER.md in the installer's Licenses folders, or None when it cannot be opened."""
    with tempfile.TemporaryDirectory(prefix="source-gate-offer-") as td:
        root = unpack(installer, Path(td))
        if root is None:
            return None
        return [(Path(dp) / "SOURCE-OFFER.md").read_text(encoding="utf-8", errors="replace")
                for dp, _dn, fn in sorted(os.walk(root)) if LICENSES_MARKER in fn and "SOURCE-OFFER.md" in fn]


def public_source_problems(release: dict, repository: str, tag: str, commit: str, offers: dict, get_json=None) -> list[str]:
    """The sources are where the snap says they are, and that place is public (owner ruling 2026-12-25, extended to every public channel):
      * the GitHub Release is the published (not draft) release `tag` of `repository`, and `repository` is public: its assets are the source
        files snap_sources_published matched;
      * every first-party address each snap's SOURCE-OFFER.md gives (`git clone <url> && git checkout <commit>`) is a commit of a public GitHub
        repository, and the offer gives `repository` at `commit` (the commit the snaps were built from) among them.
    offers: {snap name: [SOURCE-OFFER.md texts] or None (could not be opened)}. get_json(url) reads the GitHub REST API (tests inject it)."""
    get_json = get_json or _github_json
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
    public: dict = {}

    def is_public(repo: str) -> str | None:
        if repo not in public:
            try:
                doc = get_json(f"{GITHUB_API}/repos/{repo}")
                public[repo] = None if isinstance(doc, dict) and doc.get("private") is False and doc.get("full_name", "").lower() == repo.lower() \
                    else f"{repo} is not a public GitHub repository"
            except Exception as e:            # 404 (private or absent), network, JSON: fail closed
                public[repo] = f"{repo} could not be read as a public GitHub repository ({type(e).__name__}: {e})"
        return public[repo]

    if (p := is_public(repository)) is not None:
        out.append(p)
    checked: dict = {}
    for snap, texts in sorted(offers.items()):
        if texts is None:
            out.append(f"{snap}: could not be opened, so the source addresses it gives cannot be checked (the gate fails closed)")
            continue
        if not texts:
            out.append(f"{snap}: no SOURCE-OFFER.md, so it gives no source address")
            continue
        for text in texts:
            pairs = set(_CLONE.findall(text))
            named = set()
            for url, sha in sorted(pairs):
                if not _SHA.fullmatch(sha):
                    out.append(f"{snap}: the source offer gives {url} at {sha!r}, not a full commit id: that is not an exact version")
                    continue
                m = _GITHUB_REPO_URL.fullmatch(url)
                if m is None:
                    out.append(f"{snap}: the source offer gives {url} at {sha[:12]}, not a GitHub repository address this gate can check is public")
                    continue
                repo = f"{m.group(1)}/{m.group(2)}"
                named.add((repo.lower(), sha))
                if (repo, sha) not in checked:
                    prob = is_public(repo)
                    if prob is None:
                        try:
                            doc = get_json(f"{GITHUB_API}/repos/{repo}/commits/{sha}")
                            prob = None if isinstance(doc, dict) and doc.get("sha") == sha else f"{repo} has no commit {sha}"
                        except Exception as e:
                            prob = f"{repo} commit {sha[:12]} could not be read ({type(e).__name__}: {e})"
                    checked[(repo, sha)] = prob
                if checked[(repo, sha)] is not None:
                    out.append(f"{snap}: the source offer gives {url} at {sha[:12]}, but {checked[(repo, sha)]}")
            if (repository.lower(), commit) not in named:
                out.append(f"{snap}: the source offer does not give `git clone https://github.com/{repository} && git checkout {commit}`, the commit the "
                           "snap was built from")
    return out


def snap_sources_published(release: dict, snaps: list, assets_dir: Path, commit: str | None, tools: dict | None = None, *, repository: str, tag: str,
                           get_json=None) -> list[str]:
    """The GitHub Release (gh api .../releases/tags/T) already carries, as assets whose API digest is their sha256, the inventory of each snap about
    to be uploaded, the snap source index and every file it lists; each inventory passes; each snap's Licenses folder passes licences_problems; and
    public_source_problems: that release is the published release `tag` of the public `repository`, and every first-party source address the snaps'
    offers give is a public commit. assets_dir holds the inventories and the index downloaded from that release."""
    tools = tools or INV.load_tools()
    if not isinstance(release, dict) or not release.get("assets"):
        return ["the GitHub Release has no assets: the snap's sources are published there first (release-publish, group snap)"]
    pub = public_source_problems(release, repository, tag, commit or "", {s.name: offer_texts(s) for s in snaps}, get_json)
    digests = {}
    for a in release["assets"]:
        d = str(a.get("digest") or "")
        if d.startswith("sha256:"):
            digests[d[7:]] = a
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
    s.add_argument("--gated-out", type=Path, help="on success only: write `sha256  name` of every snap that passed, the list the upload step uploads")
    v = sub.add_parser("verbatim-in-directory")
    v.add_argument("--dir", required=True, type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "snap-sources-published":
        snaps = sorted(a.snaps.glob("*.snap"))
        before = {p.name: INV.sha256_file(p) for p in snaps}
        probs = ["no .snap to check"] if not snaps else snap_sources_published(json.loads(a.release_json.read_text(encoding="utf-8")), snaps, a.assets_dir,
                                                                                  a.commit, repository=a.repository, tag=a.release_tag)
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
