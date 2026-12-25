#!/usr/bin/env python3
"""Publish, on an EXISTING release, the exact Ubuntu sources of the Linux bundles that release already distributes (owner ruling 2026-12-25 for
release r0prime-v0.1.12, desktop 0.1.11). Driven by .github/workflows/backfill-linux-sources.yml; standard library only.

  backfill_linux_sources.py fetch      --plan P --arch amd64|arm64 --out DIR      download the published files of that architecture, digests checked
  backfill_linux_sources.py inventory  --plan P --arch A --dir DIR --out DIR       ubuntu_archive.py scan of each bundle (nothing is rebuilt)
  backfill_linux_sources.py stage      --plan P --inventories DIR --sources DIR --into NEWDIR   the files to put on the release, under their asset names
  backfill_linux_sources.py upload-plan --plan P --release-json F --assets F --staged DIR    names to upload (an identical asset already there is skipped)
  backfill_linux_sources.py published-check --plan P --before F --after F --staged DIR   (the release's assets as JSON lines)

The plan (packaging/release/backfill/<release tag>-linux-sources.json) names each bundle, where it was published and its digest: the AppImages and
.debs by the sha256 the release's signed manifest records, the snaps by the Snap Store's sha3-384. What goes on the release: each bundle's
inventory (the exact package, version, source package and source version of every bundled file, matched by bytes or ELF build ID against the
archive's own .deb files), one index of the source files, and the source files themselves, the Ubuntu archive's bytes. Only adds: an asset of
the same name with other bytes refuses the run, and nothing already on the release is replaced or removed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packaging" / "sbom"))
import linux_bundle_inventory as L  # noqa: E402
import ubuntu_archive as A  # noqa: E402
import ubuntu_sources as U  # noqa: E402

SCHEMA = "redevops.linux-sources-backfill/1"
MAX_ASSETS = 1000
SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
DOWNLOAD_HOSTS = ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com", "api.snapcraft.io",
                  "canonical-lgw01.cdn.snapcraftcontent.com", "snapcraftcontent.com")


class Refused(Exception):
    pass


def load_plan(path: Path) -> dict:
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    if plan.get("schema") != SCHEMA:
        raise Refused(f"the plan is not {SCHEMA}")
    names = [a["inventory_asset"] for a in plan["artifacts"]] + [plan["index_asset"]]
    if len(set(names)) != len(names) or not all(SAFE.match(n) for n in names):
        raise Refused("inventory and index asset names must be unique and plain")
    for a in plan["artifacts"]:
        if a["kind"] not in L.KINDS or a["arch"] not in L.ARCHES or not re.fullmatch(r"[0-9a-f]{64}", str(a.get("sha256"))):
            raise Refused(f"{a.get('name')}: kind, arch and sha256 are required")
    return plan


def _download(url: str) -> bytes:
    host = urllib.parse.urlparse(url).hostname or ""
    if not any(host == h or host.endswith("." + h) for h in DOWNLOAD_HOSTS):
        raise Refused(f"refusing to download from {host}")
    with urllib.request.urlopen(urllib.request.Request(url, headers=U.UA), timeout=900) as r:
        return r.read()


def fetch(plan: dict, arch: str, out: Path, download=_download) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    got = []
    wanted = [dict(plan["debs"][arch], name=plan["debs"][arch]["asset"], from_="release-asset")] + \
        [dict(a, from_=a["from"]) for a in plan["artifacts"] if a["arch"] == arch]
    for a in wanted:
        if a["from_"] == "release-asset":
            url = f"https://github.com/{plan['repository']}/releases/download/{plan['release_tag']}/{a['name']}"
        elif a["from_"] == "snap-store":
            url = a["url"]
        else:
            raise Refused(f"{a['name']}: unknown origin {a['from_']}")
        data = download(url)
        if hashlib.sha256(data).hexdigest() != a["sha256"] or len(data) != a["size"]:
            raise Refused(f"{a['name']}: the downloaded file is not the published one (sha256 or size)")
        if a.get("sha3_384") and hashlib.sha3_384(data).hexdigest() != a["sha3_384"]:
            raise Refused(f"{a['name']}: not the Snap Store's revision {a.get('revision')} (sha3-384)")
        p = out / a["name"]
        p.write_bytes(data)
        got.append(p)
    return got


def inventory(plan: dict, arch: str, directory: Path, out: Path, names, cache: Path, scan=A.scan) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    deb = directory / plan["debs"][arch]["asset"]
    written = []
    for a in plan["artifacts"]:
        if a["arch"] != arch:
            continue
        inv = scan(directory / a["name"], a["kind"], arch, deb, datetime.fromisoformat(a["built_before"]), cache,
                   bool(a.get("first_party_by_path")), None, names)
        if inv["artifact"]["sha256"] != a["sha256"]:
            raise Refused(f"{a['name']}: the inventory is of another file")
        p = out / a["inventory_asset"]
        p.write_text(json.dumps(inv, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        written.append(p)
        print(f"{a['name']}: {len(inv['packages'])} packages from {len(inv['sources'])} source packages; unresolved {len(inv['unresolved'])}")
        for u in inv["unresolved"]:
            print(f"UNRESOLVED: {a['name']}: {u}")
    return written


def stage(plan: dict, inventories: Path, sources: Path, into: Path) -> list[str]:
    """inventories/<inventory_asset> for every bundle, sources/<index_asset> and every file it names: copied into `into`, checked.
    Only attribution is required here (no unresolved file). The distribution checks of linux_bundle_inventory.problems() are not applied:
    they judge what a NEW build must carry (each package's own copyright file, packages not to ship such as libjbig0), and the published
    0.1.11 bytes cannot change - what this run adds to the release is their exact sources and inventories, which is what it can add."""
    if into.exists() and any(into.iterdir()):
        raise Refused(f"{into.name} is not empty")
    into.mkdir(parents=True, exist_ok=True)
    invs = []
    for a in plan["artifacts"]:
        p = inventories / a["inventory_asset"]
        inv = json.loads(p.read_text(encoding="utf-8"))
        if inv.get("schema") != L.SCHEMA or inv["artifact"]["sha256"] != a["sha256"]:
            raise Refused(f"{p.name}: not the inventory of {a['name']}")
        if inv.get("unresolved"):
            raise Refused(f"{p.name}: {len(inv['unresolved'])} files are not attributed")
        invs.append(inv)
        shutil.copyfile(p, into / p.name)
    index_path = sources / plan["index_asset"]
    index = json.loads(index_path.read_text(encoding="utf-8"))
    probs = U.verify(index, sources, invs)
    if probs:
        raise Refused("; ".join(probs[:5]))
    shutil.copyfile(index_path, into / index_path.name)
    for p in index["packages"]:
        for f in p["files"]:
            if not SAFE.match(f["asset"]):
                raise Refused(f"{f['asset']}: not a plain asset name")
            if not (into / f["asset"]).exists():
                shutil.copyfile(sources / f["asset"], into / f["asset"])
    return sorted(x.name for x in into.iterdir())


def _assets(assets_jsonl: Path) -> dict:
    """{name: asset} from the release's assets, one JSON object per line (gh api --paginate .../assets --jq '.[]')."""
    out = {}
    for line in Path(assets_jsonl).read_text(encoding="utf-8").splitlines():
        if line.strip():
            a = json.loads(line)
            out[a["name"]] = a
    return out


def upload_plan(plan: dict, release_json: Path, assets_jsonl: Path, staged: Path) -> list[str]:
    raw = Path(release_json).read_text(encoding="utf-8").strip()
    if not raw:
        raise Refused("the release does not exist: this workflow only adds to a published release")
    doc = json.loads(raw)
    if doc.get("tag_name") != plan["release_tag"] or doc.get("draft"):
        raise Refused(f"the release is {doc.get('tag_name')} (draft: {doc.get('draft')}), the plan is for the published {plan['release_tag']}")
    have = _assets(assets_jsonl)
    todo, clash = [], []
    for p in sorted(staged.iterdir()):
        a = have.get(p.name)
        if a is None:
            todo.append(p.name)
            continue
        if a.get("digest") != "sha256:" + L.sha256_file(p):
            clash.append(p.name)
    if clash:
        raise Refused(f"assets already on the release with other bytes (nothing is replaced): {clash[:10]}")
    if len(have) + len(todo) > MAX_ASSETS:
        raise Refused(f"{len(have)} + {len(todo)} assets: more than a release holds ({MAX_ASSETS})")
    return todo


def published_problems(plan: dict, before: Path, after: Path, staged: Path) -> list[str]:
    b, a = _assets(before), _assets(after)
    out = []
    for name, asset in b.items():
        if name not in a or a[name].get("digest") != asset.get("digest"):
            out.append(f"{name}: an asset that was on the release before is changed or gone")
    for p in sorted(staged.iterdir()):
        got = a.get(p.name)
        if got is None:
            out.append(f"{p.name}: not on the release")
        elif got.get("digest") != "sha256:" + L.sha256_file(p):
            out.append(f"{p.name}: on the release with other bytes")
    extra = sorted(set(a) - set(b) - {p.name for p in staged.iterdir()})
    out += [f"{n}: on the release, but not a file this run staged" for n in extra]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--plan", required=True, type=Path)
    f.add_argument("--arch", required=True, choices=sorted(L.ARCHES))
    f.add_argument("--out", required=True, type=Path)
    i = sub.add_parser("inventory")
    i.add_argument("--plan", required=True, type=Path)
    i.add_argument("--arch", required=True, choices=sorted(L.ARCHES))
    i.add_argument("--dir", required=True, type=Path)
    i.add_argument("--out", required=True, type=Path)
    i.add_argument("--cache", type=Path, default=Path("deb-cache"))
    s = sub.add_parser("stage")
    s.add_argument("--plan", required=True, type=Path)
    s.add_argument("--inventories", required=True, type=Path)
    s.add_argument("--sources", required=True, type=Path)
    s.add_argument("--into", required=True, type=Path)
    u = sub.add_parser("upload-plan")
    u.add_argument("--plan", required=True, type=Path)
    u.add_argument("--release-json", required=True, type=Path)
    u.add_argument("--assets", required=True, type=Path)
    u.add_argument("--staged", required=True, type=Path)
    c = sub.add_parser("published-check")
    c.add_argument("--plan", required=True, type=Path)
    c.add_argument("--before", required=True, type=Path)
    c.add_argument("--after", required=True, type=Path)
    c.add_argument("--staged", required=True, type=Path)
    a = ap.parse_args(argv)
    try:
        plan = load_plan(a.plan)
        if a.cmd == "fetch":
            for p in fetch(plan, a.arch, a.out):
                print(f"{p.name}: digest checked")
        elif a.cmd == "inventory":
            names = L.host_index(Path("/"), a.arch) if Path("/var/lib/dpkg/status").is_file() else None
            written = inventory(plan, a.arch, a.dir, a.out, names, a.cache)
            if any(json.loads(p.read_text())["unresolved"] for p in written):
                return 1
        elif a.cmd == "stage":
            names = stage(plan, a.inventories, a.sources, a.into)
            print(f"staged {len(names)} files")
        elif a.cmd == "upload-plan":
            for n in upload_plan(plan, a.release_json, a.assets, a.staged):
                print(n)
        else:
            probs = published_problems(plan, a.before, a.after, a.staged)
            for p in probs:
                print(f"PROBLEM: {p}")
            return 1 if probs else 0
    except (Refused, L.Refused, U.Refused, OSError, ValueError, KeyError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
