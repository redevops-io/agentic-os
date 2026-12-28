#!/usr/bin/env python3
"""The GHCR OCI artifact of desktop installers (ghcr.io/redevops-io/agentic-apps-desktop): its annotations, and whether a manifest read from the registry
is exactly the files of a directory in that layout. Standard library only. Used by .github/workflows/oci-desktop-release.yml.

    oci_desktop_artifact.py annotations --version V --title T --revision COMMIT --out FILE   the manifest annotations, an oras --annotation-file
    oci_desktop_artifact.py check --oci-manifest FILE --dir DIR [--annotations FILE]         exit 0: the layout, and exactly DIR's files; 1: not

The layout is the one of the tags pushed before (0.6.1-*): an OCI image manifest of artifactType application/vnd.redevops.agentic-apps.desktop.v1, the empty
config, one layer per file (mediaType application/octet-stream, annotation org.opencontainers.image.title = the file name) and the manifest annotations
created, description, revision, source, title and version. `check` without --annotations compares the files only (a tag that exists already: its created time
is its own); with --annotations, the manifest annotations must be those too (a tag read back after this run pushed it)."""
from __future__ import annotations

import argparse
import hashlib
import json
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
    a = ap.parse_args(argv)
    if a.cmd == "annotations":
        Path(a.out).write_text(json.dumps(annotations(a.version, a.title, a.revision), indent=1, sort_keys=True) + "\n", encoding="utf-8")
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
