#!/usr/bin/env python3
"""The privacy gate for container images.

  image_gate.py scan-layout LAYOUT.tar --record NEWFILE [--image ghcr.io/ORG/NAME] [--require-denylist]    BEFORE a push: an OCI layout built locally (buildx type=oci)
  image_gate.py verify-pushed --record FILE --ref REPO@sha256:...               AFTER it: the pushed images are made of the scanned blobs
  image_gate.py scan-published --ref ghcr.io/ORG/NAME:TAG [--platform os/arch] [--require-denylist]     a public image, read without a credential

The one exact file pin that exists (PX-3, edge-sentinel's context_runtime licence paragraph; privacy_scan.py, "EXACT PINS") applies only when the
image is named: --image for scan-layout, and the reference itself for scan-published. Without a name nothing is pinned.

An image is scanned as its configuration (environment, labels, build history) and its layers. Layers carry a whole operating system and third-party
packages, so the INSTALLER profile of privacy_scan.py applies: identity and secret rules. A layer that cannot be read is a failure.
scan-layout records every platform's configuration and layer digests; verify-pushed fails unless what the registry serves under the pushed
digest has exactly those. Attestation manifests (SBOM, provenance) are written by the push itself and are not part of this comparison.

Standard library only (verify-pushed and a private registry need `docker buildx`). Output never contains a matched value.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import privacy_scan  # noqa: E402

ROOT = HERE.parents[1]
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.list.v2+json", "application/vnd.docker.distribution.manifest.v2+json"])


class Refused(Exception):
    pass


def platform_of(entry: dict) -> str | None:
    p = entry.get("platform") or {}
    if (entry.get("annotations") or {}).get("vnd.docker.reference.type") == "attestation-manifest" or p.get("os") == "unknown":
        return None
    return f"{p.get('os', '?')}/{p.get('architecture', '?')}" + (f"/{p['variant']}" if p.get("variant") else "")


def images(read, document: dict, platform: str = "linux/amd64"):
    """(platform, manifest) for every image under an index or manifest. `read(digest)` returns the blob's bytes."""
    if "manifests" not in document:
        yield platform, document
        return
    for entry in document["manifests"]:
        if (entry.get("annotations") or {}).get("vnd.docker.reference.type") == "attestation-manifest":
            continue
        child = json.loads(read(entry["digest"]))
        name = platform_of(entry)
        if "manifests" in child:
            yield from images(read, child, platform)
            continue
        if name is None:
            if entry.get("platform"):
                continue
            name = platform
        yield name, child


def digests(manifest: dict) -> dict:
    return {"config": manifest["config"]["digest"], "layers": [x["digest"] for x in manifest["layers"]]}


def scan_blobs(s: privacy_scan.Scanner, platform: str, manifest: dict, read) -> None:
    label = platform.replace("/", "-")
    for index, entry in enumerate([manifest["config"], *manifest["layers"]]):
        data = read(entry["digest"])
        if "sha256:" + hashlib.sha256(data).hexdigest() != entry["digest"]:
            raise Refused("a blob does not match its digest")
        name = f"{label}-{'config' if index == 0 else f'{index:02d}'}.layer"          # .layer: the installer profile
        # a MEMBER of a published image, not an installer file by itself: the configuration is plain JSON, a layer a compressed tar
        s.files += 1
        s.member(data, name, name, "installer", 1)


def new_scanner(require: bool, image: str | None = None) -> privacy_scan.Scanner:
    """`image` is the repository the layers belong to (ghcr.io/ORG/NAME). Only the exact file pins of THAT image apply (privacy_scan.py, PX-3);
    without it no pin applies."""
    s = privacy_scan.build_scanner([], ROOT / "LICENSE.md", True)
    s.image = image
    if require:
        privacy_scan.require_denylist(s)
    return s


def repository_of(ref: str) -> str:
    """ghcr.io/ORG/NAME from ghcr.io/ORG/NAME:TAG or ghcr.io/ORG/NAME@sha256:..."""
    return ref.partition("@")[0] if "@" in ref else ref.rpartition(":")[0]


def verdict(s: privacy_scan.Scanner) -> int:
    return privacy_scan.print_report(s)


def scan_layout(a) -> int:
    if a.record.exists():
        raise Refused("the record file exists")
    s = new_scanner(a.require_denylist, a.image)
    with tarfile.open(a.layout) as tar:
        members = {m.name.lstrip("./"): m for m in tar.getmembers() if m.isfile()}

        def read(digest: str) -> bytes:
            algorithm, _, value = digest.partition(":")
            return tar.extractfile(members[f"blobs/{algorithm}/{value}"]).read()

        record = {}
        for platform, manifest in images(read, json.loads(tar.extractfile(members["index.json"]).read())):
            scan_blobs(s, platform, manifest, read)
            record[platform] = digests(manifest)
    if not record:
        raise Refused("the layout holds no image: that is not a pass")
    rc = verdict(s)
    if not rc:
        a.record.write_text(json.dumps({"schema": "redevops.scanned-image/1", "platforms": record}, indent=1, sort_keys=True) + "\n")
    return rc


def inspect_raw(ref: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PRIVACY_")}
    q = subprocess.run(["docker", "buildx", "imagetools", "inspect", "--raw", ref], capture_output=True, env=env, timeout=600)
    if q.returncode:
        raise Refused("the pushed manifest could not be read back")
    return q.stdout


def verify_pushed(a) -> int:
    scanned = json.loads(a.record.read_text())["platforms"]
    repo, at, digest = a.ref.partition("@")
    if not at or not digest.startswith("sha256:"):
        raise Refused("--ref must name the pushed image by digest")

    def read(d: str) -> bytes:
        return inspect_raw(f"{repo}@{d}")

    pushed = {platform: digests(m) for platform, m in images(read, json.loads(read(digest)), next(iter(scanned)))}
    if pushed != scanned:
        differing = sorted(p for p in set(pushed) | set(scanned) if pushed.get(p) != scanned.get(p))
        raise Refused(f"THE PUSHED IMAGE IS NOT THE SCANNED IMAGE for {differing}: do not sign or announce it; tell the owner")
    print(f"the pushed image is the scanned image: {len(pushed)} platform(s), configuration and layer digests identical")
    return 0


def registry_reader(ref: str):
    name, _, tag = ref.removeprefix("ghcr.io/").rpartition(":")
    if "@" in ref:
        name, _, tag = ref.removeprefix("ghcr.io/").partition("@")
    if not ref.startswith("ghcr.io/") or not name:
        raise Refused("--ref must be ghcr.io/ORG/NAME:TAG or @sha256:...")

    def get(url: str, headers: dict) -> bytes:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "release-check", **headers}), timeout=900) as r:
            return r.read()

    token = json.loads(get(f"https://ghcr.io/token?scope=repository:{name}:pull", {}))["token"]
    headers = {"Authorization": "Bearer " + token, "Accept": ACCEPT}
    manifests = lambda x: get(f"https://ghcr.io/v2/{name}/manifests/{x}", headers)

    def read(digest: str) -> bytes:
        try:
            return get(f"https://ghcr.io/v2/{name}/blobs/{digest}", headers)
        except urllib.error.HTTPError:
            return manifests(digest)

    def read_any(digest: str) -> bytes:
        try:
            return manifests(digest)
        except urllib.error.HTTPError:
            return read(digest)

    return json.loads(manifests(tag)), read_any, read


def scan_published(a) -> int:
    s = new_scanner(a.require_denylist, repository_of(a.ref))
    top, read_manifest, read_blob = registry_reader(a.ref)
    done = 0
    for platform, manifest in images(read_manifest, top, a.platform):
        if "manifests" in top and platform != a.platform:
            continue
        scan_blobs(s, platform, manifest, read_blob)
        done += 1
    if not done:
        raise Refused(f"no {a.platform} image under that reference: that is not a pass")
    return verdict(s)


def main(argv=None) -> int:
    ap = privacy_scan._QuietParser(prog="image_gate.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=privacy_scan._QuietParser)
    layout = sub.add_parser("scan-layout")
    layout.add_argument("layout", type=Path)
    layout.add_argument("--record", type=Path, required=True)
    layout.add_argument("--image", help="the repository the layout will be pushed to, ghcr.io/ORG/NAME: the exact file pins of that image apply (none without it)")
    pushed = sub.add_parser("verify-pushed")
    pushed.add_argument("--record", type=Path, required=True)
    pushed.add_argument("--ref", required=True)
    public = sub.add_parser("scan-published")
    public.add_argument("--ref", required=True)
    public.add_argument("--platform", default="linux/amd64")
    for p in (layout, public):
        p.add_argument("--require-denylist", action="store_true")
    try:
        a = ap.parse_args(argv)
        return {"scan-layout": scan_layout, "verify-pushed": verify_pushed, "scan-published": scan_published}[a.cmd](a)
    except (Refused, privacy_scan.ConfigError) as e:
        print(f"image gate: REFUSED: {e}", file=sys.stderr)
        return 1
    except (SystemExit, KeyboardInterrupt):
        raise
    except BaseException as e:  # noqa: BLE001 - an error text can quote a path or a name
        print(f"image gate: REFUSED: internal error ({type(e).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.excepthook = lambda kind, value, trace: print(f"image gate: internal error ({kind.__name__})", file=sys.stderr)
    sys.exit(main())
