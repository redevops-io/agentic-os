#!/usr/bin/env python3
"""The GHCR OCI artifact of desktop installers (ghcr.io/redevops-io/agentic-apps-desktop): its annotations, and whether a manifest read from the registry
is exactly the files of a directory in that layout. Standard library only. Used by .github/workflows/oci-desktop-release.yml.

    oci_desktop_artifact.py annotations --version V --title T --revision COMMIT --out FILE   the manifest annotations, an oras --annotation-file
    oci_desktop_artifact.py check --oci-manifest FILE --dir DIR [--annotations FILE]         exit 0: the layout, and exactly DIR's files; 1: not
    oci_desktop_artifact.py assets --signed-manifest FILE                                    the GitHub Release asset names of every file it names
    oci_desktop_artifact.py plan --signed-manifest FILE --signed-dir DIR --version V --release-files DIR --into DIR
                                                                                             one directory per platform tag, and manifest/
    oci_desktop_artifact.py installers --dir DIR                                             every installer under DIR/<tag>/, one path a line
    oci_desktop_artifact.py source-check --dir DIR --commit C                                each one's source offer and notices (source_gate.py)

The whole desktop set is mirrored (owner decision 2026-12-28). There is one tag per platform, <app version>-<platform>, and one for the release manifest,
<app version>-manifest. The tags of the GitHub Release's installers are a byte-identical mirror of what release-publish published. `plan` reads each file
that the owner-signed release-manifest.json (schema /1) names under platforms and sbom, from the files downloaded from the published release. It refuses a
file that is missing (its group is not published yet), that differs from the manifest by sha256 or size, that is not of the app version, or that has no
platform tag. It writes nothing unless every file verifies. The platform tags:

  macos-arm64     platforms.macos  *_aarch64.dmg                         sbom-macos-arm64.cdx.json
  windows-x64     platforms.windows  *_x64_en-US.msi, *_x64-setup.exe    sbom-windows-x64.cdx.json
  linux-amd64     platforms.linux  *_amd64.deb, *_amd64.AppImage         sbom-linux-amd64.cdx.json
  linux-arm64     platforms.linux  *_arm64.deb, *_aarch64.AppImage       sbom-linux-arm64.cdx.json
  windows-arm64   ghcr_artifacts.windows-arm64, from the arm64 signing run (release_manifest.py oci-check), not from the release: no SBOM yet
  manifest        release-manifest.json, release-manifest.json.sig, release-signing-key.pub

Each platform tag also carries those three files, as the 0.6.1-* tags do. Snaps are not mirrored: the Snap Store distributes them.

The layout is the one of the tags pushed before (0.6.1-*): an OCI image manifest of artifactType application/vnd.redevops.agentic-apps.desktop.v1, the empty
config, one layer per file (mediaType application/octet-stream, annotation org.opencontainers.image.title = the file name) and the manifest annotations
created, description, revision, source, title and version. `check` without --annotations compares the files only (a tag that exists already: its created time
is its own); with --annotations, the manifest annotations must be those too (a tag read back after this run pushed it)."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import sys
import time
from pathlib import Path

ARTIFACT_TYPE = "application/vnd.redevops.agentic-apps.desktop.v1"
MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
EMPTY_CONFIG = {"mediaType": "application/vnd.oci.empty.v1+json", "digest": "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a", "size": 2}
LAYER_TYPE = "application/octet-stream"
TITLE = "org.opencontainers.image.title"
SOURCE = "https://github.com/redevops-io/agentic-os"
#: the release key (packaging/signing/release-signing-key.pub) that signs release-manifest.json, as the earlier tags name it
RELEASE_KEY_FPR = "SHA256:wUoE8wxKJpmtTH7GqWXMIl9/BW0SH1Isc5/w9HEiwqA"
#: the files of the owner-signed release manifest, carried by every tag and alone by <version>-manifest
MANIFEST_FILES = ("release-manifest.json", "release-manifest.json.sig", "release-signing-key.pub")
#: the platform tags mirrored from the GitHub Release: the key of the signed manifest's platforms they come from, and the installer name endings
RELEASE_TAGS = {"macos-arm64": ("macos", ("_aarch64.dmg",)), "windows-x64": ("windows", ("_x64_en-us.msi", "_x64-setup.exe")),
                "linux-amd64": ("linux", ("_amd64.deb", "_amd64.appimage")), "linux-arm64": ("linux", ("_arm64.deb", "_aarch64.appimage"))}
HEX64 = re.compile(r"[0-9a-f]{64}")
REPO_ROOT = Path(__file__).resolve().parents[2]


def annotations(version: str, title: str, revision: str, created: str | None = None) -> dict:
    return {"$manifest": {"org.opencontainers.image.created": created or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                          "org.opencontainers.image.description": f"Signed desktop installers; verify with release-manifest.json.sig (SSHSIG, key {RELEASE_KEY_FPR})",
                          "org.opencontainers.image.revision": revision, "org.opencontainers.image.source": SOURCE, TITLE: title,
                          "org.opencontainers.image.version": version}}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def problems(manifest, directory: Path, want_annotations: dict | None = None) -> list:
    """Why this OCI manifest is not the layout, or not exactly the regular files of `directory` (by title, sha256 and size). Empty: it is."""
    if not isinstance(manifest, dict):
        return ["not an OCI manifest (JSON object)"]
    out = []
    if manifest.get("schemaVersion") != 2 or manifest.get("mediaType") != MANIFEST_TYPE or manifest.get("artifactType") != ARTIFACT_TYPE:
        out.append(f"not an OCI image manifest of artifactType {ARTIFACT_TYPE}")
    config = manifest.get("config") or {}
    if {k: config.get(k) for k in EMPTY_CONFIG} != EMPTY_CONFIG:
        out.append("the config is not the empty descriptor")
    layers = manifest.get("layers") if isinstance(manifest.get("layers"), list) else []
    titles = [str(((x or {}).get("annotations") or {}).get(TITLE, "")) for x in layers]
    if len(set(titles)) != len(titles) or "" in titles:
        out.append("a layer without a title, or two layers with one title")
    if any((x or {}).get("mediaType") != LAYER_TYPE for x in layers):
        out.append(f"a layer that is not {LAYER_TYPE}")
    pushed = {t: (str((x or {}).get("digest")), (x or {}).get("size")) for t, x in zip(titles, layers)}
    files = sorted(p for p in directory.iterdir() if p.is_file() and not p.is_symlink()) if directory.is_dir() else []
    if directory.is_dir() and any(not (p.is_file() and not p.is_symlink()) for p in directory.iterdir()):
        out.append(f"{directory.name} holds something that is not a regular file")
    here = {p.name: ("sha256:" + sha256_file(p), p.stat().st_size) for p in files}
    if not here:
        out.append(f"{directory.name} holds no file")
    missing, extra = sorted(set(here) - set(pushed)), sorted(set(pushed) - set(here))
    if missing or extra:
        out.append(f"the layers are not the files: not in the artifact {missing}, not among the files {extra}")
    differ = sorted(n for n in set(here) & set(pushed) if here[n] != pushed[n])
    if differ:
        out.append(f"layers whose sha256 or size is not the file's: {differ}")
    if want_annotations is not None:
        want = want_annotations.get("$manifest", want_annotations)
        if (manifest.get("annotations") or {}) != want:
            out.append("the manifest annotations are not the ones this run wrote")
    return out


def release_asset_name(name: str) -> str:
    """The name GitHub gives an uploaded file (a space becomes a dot), as packaging/acceptance/release_assets_check.py reads it."""
    return name.replace(" ", ".")


def tag_of(platform_key: str, name: str):
    """The platform tag of a file the signed manifest names under platforms[platform_key]; None: it has none."""
    leaf = name.lower()
    hits = [t for t, (key, ends) in RELEASE_TAGS.items() if key == platform_key and leaf.endswith(ends)]
    return hits[0] if len(hits) == 1 else None


def entries(signed: dict) -> tuple:
    """({tag: [entry, ...]}, problems): each file of the signed manifest's platforms and sbom, by platform tag."""
    out, problems = {t: [] for t in RELEASE_TAGS}, []
    if not isinstance(signed, dict) or signed.get("schema") != "redevops.release-manifest/1":
        return out, ["the signed release-manifest.json is not schema redevops.release-manifest/1"]
    platforms = signed.get("platforms")
    if not isinstance(platforms, dict) or not platforms:
        return out, ["the signed release-manifest.json names no platforms"]
    for key, files in sorted(platforms.items()):
        for f in files if isinstance(files, list) else [files]:
            name = str(f.get("name", "")) if isinstance(f, dict) else ""
            tag = tag_of(key, name)
            if tag is None:
                problems.append(f"platforms.{key}: {name or f!r} has no platform tag (known: {', '.join(RELEASE_TAGS)}); nothing is mirrored")
            else:
                out[tag].append(f)
    for f in signed.get("sbom") or []:
        name = str(f.get("name", "")) if isinstance(f, dict) else ""
        m = re.fullmatch(r"sbom-(.+)\.cdx\.json", name)
        if not m or m.group(1) not in out:
            problems.append(f"sbom: {name or f!r} is the SBOM of no platform tag ({', '.join(RELEASE_TAGS)})")
        else:
            out[m.group(1)].append(f)
    for tag, files in out.items():
        if not any(not str(f.get("name", "")).startswith("sbom-") for f in files):
            problems.append(f"{tag}: the signed release-manifest.json names no installer for it: the whole desktop set is mirrored or nothing is")
    return out, problems


def plan_problems(signed: dict, version: str, release_files: Path) -> tuple:
    """({tag: [(name, path), ...]}, problems): every file the signed manifest names, found among the files downloaded from the published release under its
    release asset name, with the manifest's sha256 and size, each installer of the app version."""
    by_tag, problems = entries(signed)
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version or ""):
        problems.append(f"version {version!r} is not MAJOR.MINOR.PATCH")
    found: dict = {}
    seen = set()
    for tag, files in by_tag.items():
        found[tag] = []
        for f in files:
            name, sha, size = str(f.get("name")), str(f.get("sha256")), f.get("size")
            if not name or name in seen or "/" in name or "\\" in name or name in MANIFEST_FILES:
                problems.append(f"{tag}: {name!r} is named twice, or is not a plain file name")
                continue
            seen.add(name)
            if not name.startswith("sbom-") and f"_{version}_" not in name:
                problems.append(f"{tag}: {name} is not an installer of app version {version}")
            p = release_files / release_asset_name(name)
            if not p.is_file() or p.is_symlink():
                problems.append(f"{tag}: {release_asset_name(name)} is not on the published release (a group the signed manifest names is not published yet)")
                continue
            if not HEX64.fullmatch(sha) or p.stat().st_size != size or sha256_file(p) != sha:
                problems.append(f"{tag}: {release_asset_name(name)} on the release is not the file the signed manifest names (sha256 or size)")
                continue
            found[tag].append((name, p))
    return found, problems


def plan(signed_path: Path, signed_dir: Path, version: str, release_files: Path, into: Path) -> list:
    """Write into/<tag>/ for every platform tag of the GitHub Release (its files under their manifest names, and the three signed-manifest files) and
    into/manifest/; nothing is written unless every file verifies. Returns the directory names written."""
    signed = json.loads(signed_path.read_text(encoding="utf-8"))
    found, problems = plan_problems(signed, version, release_files)
    for n in MANIFEST_FILES:
        if not (signed_dir / n).is_file():
            problems.append(f"{n}: not in {signed_dir.name}")
    if (signed_dir / "release-manifest.json").is_file() and sha256_file(signed_dir / "release-manifest.json") != sha256_file(signed_path):
        problems.append("the signed-manifest directory holds another release-manifest.json")
    targets = [into / t for t in found] + [into / "manifest"]
    problems += [f"{d.name}: exists already" for d in targets if d.exists()]
    if problems:
        raise ValueError("; ".join(problems))
    for tag, files in found.items():
        (into / tag).mkdir(parents=True)
        for name, p in files:
            shutil.copyfile(p, into / tag / name)
    for d in targets:
        d.mkdir(parents=True, exist_ok=True)
        for n in MANIFEST_FILES:
            shutil.copyfile(signed_dir / n, d / n)
    return [d.name for d in targets]


def _module(name: str, path: Path):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


def installers(directory: Path) -> list:
    """Every installer (packaging/release_state.py is_installer_name) in the tag directories under `directory`."""
    rs = _module("release_state", REPO_ROOT / "packaging" / "release_state.py")
    return [p for d in sorted(directory.iterdir()) if d.is_dir() for p in sorted(d.iterdir()) if p.is_file() and rs.is_installer_name(p.name)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a_ = sub.add_parser("annotations")
    for k in ("--version", "--title", "--revision", "--out"):
        a_.add_argument(k, required=True)
    c = sub.add_parser("check")
    c.add_argument("--oci-manifest", required=True)
    c.add_argument("--dir", required=True)
    c.add_argument("--annotations")
    s = sub.add_parser("assets")
    s.add_argument("--signed-manifest", required=True)
    pl = sub.add_parser("plan")
    for k in ("--signed-manifest", "--signed-dir", "--version", "--release-files", "--into"):
        pl.add_argument(k, required=True)
    i = sub.add_parser("installers")
    i.add_argument("--dir", required=True)
    sc = sub.add_parser("source-check")
    sc.add_argument("--dir", required=True)
    sc.add_argument("--commit", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "annotations":
        Path(a.out).write_text(json.dumps(annotations(a.version, a.title, a.revision), indent=1, sort_keys=True) + "\n", encoding="utf-8")
        return 0
    if a.cmd == "assets":
        by_tag, refused = entries(json.loads(Path(a.signed_manifest).read_text(encoding="utf-8")))
        for p in refused:
            print("OCI MIRROR REFUSED: " + p, file=sys.stderr)
        if refused:
            return 1
        print("\n".join(release_asset_name(str(f["name"])) for files in by_tag.values() for f in files))
        return 0
    if a.cmd == "plan":
        try:
            written = plan(Path(a.signed_manifest), Path(a.signed_dir), a.version, Path(a.release_files), Path(a.into))
        except (OSError, ValueError) as e:
            for p in str(e).split("; "):
                print("OCI MIRROR REFUSED: " + p, file=sys.stderr)
            return 1
        print("\n".join(written))
        return 0
    if a.cmd == "installers":
        print("\n".join(str(p) for p in installers(Path(a.dir))))
        return 0
    if a.cmd == "source-check":
        gate = _module("source_gate", REPO_ROOT / "scripts" / "release" / "source_gate.py")
        paths = installers(Path(a.dir))
        found = [x for p in paths for x in gate.licences_problems(p, a.commit)]
        for p in found:
            print("OCI MIRROR REFUSED (source gate): " + p, file=sys.stderr)
        if not paths:
            print("OCI MIRROR REFUSED (source gate): no installer to check", file=sys.stderr)
        if found or not paths:
            return 1
        print(f"source gate: {len(paths)} installers, each with its source offer naming {a.commit[:12]} and every notice")
        return 0
    try:
        manifest = json.loads(Path(a.oci_manifest).read_text(encoding="utf-8"))
        want = json.loads(Path(a.annotations).read_text(encoding="utf-8")) if a.annotations else None
    except (OSError, ValueError) as e:
        print(f"OCI ARTIFACT REFUSED: unreadable ({type(e).__name__})", file=sys.stderr)
        return 1
    found = problems(manifest, Path(a.dir), want)
    for p in found:
        print("OCI ARTIFACT REFUSED: " + p, file=sys.stderr)
    if not found:
        print(f"the artifact is exactly the {sum(1 for _ in Path(a.dir).iterdir())} files of {Path(a.dir).name}, in the desktop layout")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
