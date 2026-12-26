#!/usr/bin/env python3
"""The publication command: scan the exact bytes, upload those bytes, prove by hash that they are what is public.

  publish.py github --repo OWNER/NAME --tag TAG [--create --target REF --title TITLE [--latest]] [--prerelease]
                    [--notes-file FILE] [--source-manifest M --source-groups G] --receipt NEWFILE [PUBLISHED_NAME=]FILE...
  publish.py r2     --bucket B --prefix KEY/PREFIX/ --endpoint-url URL --public-url URL --receipt NEWFILE [PUBLISHED_NAME=]FILE...
  publish.py watch  --repo OWNER/NAME [--tag TAG] [--full-within-hours N] [--require-denylist] [--json OUT]      (read only)

WHAT IT GUARANTEES, WHEN IT IS THE THING USED
  1. A private denylist is required (PRIVACY_DENYLIST or PRIVACY_DENYLIST_FILE, see privacy_scan.py).
  2. Every file, the release notes and the title are first COPIED into a private read-only snapshot; the snapshot is scanned (every installer
     must open), and only the snapshot is uploaded. A file changed on disk after the scan is not what gets published.
  3. Nothing is sent if anything is refused. Nothing is ever overwritten: an existing asset name or storage key is a refusal.
  4. A new GitHub release is created as a DRAFT and made public only after GitHub reports, for every asset, the sha256 and size that were
     scanned, no other asset, and the scanned notes. Then the public downloads are compared once more, without a credential.
  5. A receipt records names, sizes, hashes, the scanner's own hash and what was verified.
  6. An installer (by name, by its bytes, or by a manifest installer's sha256) is sent only with --source-manifest/--source-groups, as a role installer of
     those groups under its asset name, after the source gate passed on the snapshot (owner ruling 2026-12-25; privacy_scan.stage_source_problems).

WHAT IT CANNOT DO. It is a gate only for those who run it. Anyone with write access can still use the web page or `gh`/the API directly, and
anyone holding a storage token can write to the bucket. Only repository and storage settings close those routes. `watch` finds such an
upload AFTER it is public and fails loudly (.github/workflows/publication-privacy-watch.yml runs it); it prevents nothing. Like publication, it
does not read a file proved to be upstream's own source bytes (verified_upstream_sources: listed by a source index of the same release, GitHub's
digest is the indexed sha256, and that sha256 is the upstream record's, checked online); it says per release how many it set aside.

It reads no credential of its own: `gh` uses its own sign-in, `aws` the AWS_* variables of the caller. Standard library only.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import privacy_scan  # noqa: E402

ROOT = HERE.parents[1]
NOTES = "release-notes.md"


class Refused(Exception):
    """A reason that may be printed: it names no content."""


def sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def run(tool: str, *args: str, ok: tuple = (0,)) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PRIVACY_")}
    q = subprocess.run([tool, *args], capture_output=True, text=True, env=env, timeout=3600)
    if q.returncode not in ok:
        raise Refused(f"`{tool} {' '.join(args[:3])}` failed with exit {q.returncode} (its output is not repeated here)")
    return q


def fetch_sha(url: str) -> tuple[str, int]:
    """sha256 and size of what a public URL serves, asked without any credential."""
    h, n = hashlib.sha256(), 0
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "release-check"}), timeout=900) as r:
        for block in iter(lambda: r.read(1 << 20), b""):
            h.update(block)
            n += len(block)
    return h.hexdigest(), n


def scanner(require: bool) -> privacy_scan.Scanner:
    s = privacy_scan.build_scanner([], ROOT / "LICENSE.md", True)
    if require:
        privacy_scan.require_denylist(s)
    return s


class Snapshot:
    """The files to publish, copied once, read-only, hashed. Everything after the copy refers to the copy."""

    def __init__(self, where: Path, arguments: list[str], notes: Path | None, title: str | None):
        self.files: dict[str, Path] = {}
        self.dir, self.page = where / "assets", where / "page"
        self.dir.mkdir(mode=0o700)
        self.page.mkdir(mode=0o700)
        for arg in arguments:
            name, eq, src = arg.partition("=")
            if not eq or "/" in name or os.sep in name:
                name, src = "", arg
            source = Path(src)
            published = (name or source.name).replace(" ", ".")
            if published in self.files or published in ("", ".", ".."):
                raise Refused("two files would be published under one name, or a name is empty")
            self.files[published] = self._copy(source, self.dir / published)
        if not self.files and notes is None:
            raise Refused("nothing to publish")
        self.notes = self._copy(notes, self.page / NOTES) if notes else None
        self.title = None
        if title is not None:
            self.title = self.page / "release-title.txt"
            self.title.write_text(title + "\n", encoding="utf-8")
        self.hashes = {n: (sha_file(p), p.stat().st_size) for n, p in self.files.items()}
        self.notes_sha = sha_file(self.notes) if self.notes else None

    @staticmethod
    def _copy(source: Path, target: Path) -> Path:
        if source.is_symlink() or not source.is_file():
            raise Refused("every file to publish must be a regular file (not a link, not missing)")
        shutil.copyfile(source, target)
        target.chmod(0o400)
        return target

    def unchanged(self) -> None:
        for n, p in self.files.items():
            if sha_file(p) != self.hashes[n][0]:
                raise Refused("a snapshot file changed after it was hashed")
        if self.notes and sha_file(self.notes) != self.notes_sha:
            raise Refused("the notes changed after they were hashed")

    def scan(self, s: privacy_scan.Scanner) -> None:
        for n, p in self.files.items():
            s.scan_file(p, n)
        for p in sorted(self.page.iterdir()):
            s.scan_file(p, p.name)
        if privacy_scan.print_report(s):
            raise Refused("the privacy scan refused the set: nothing was sent")
        self.unchanged()


def receipt(path: Path, doc: dict) -> None:
    doc = {"schema": "redevops.publication-receipt/1", "at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "scanner_sha256": sha_file(HERE / "privacy_scan.py"), "command_sha256": sha_file(Path(__file__)), **doc}
    path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# ------------------------------------------------------------------------------------------------------------------ GitHub releases
def release_by_tag(repo: str, tag: str) -> dict | None:
    """The API record, drafts included; None when there is no release for the tag."""
    q = run("gh", "release", "view", tag, "--repo", repo, "--json", "databaseId", ok=(0, 1))
    if q.returncode:
        if "release not found" not in q.stderr.lower():
            raise Refused("could not tell whether the release exists")
        return None
    return json.loads(run("gh", "api", f"repos/{repo}/releases/{json.loads(q.stdout)['databaseId']}").stdout)


def verify_release(rel: dict, snap: Snapshot, before: dict | None) -> None:
    assets = {a["name"]: a for a in rel["assets"]}
    for name, (digest, size) in snap.hashes.items():
        a = assets.get(name)
        if a is None or a.get("digest") != "sha256:" + digest or a.get("size") != size:
            raise Refused(f"PUBLISHED BYTES DIFFER OR ARE UNPROVEN for one asset (asset id {a.get('id') if a else 'missing'}): it is not what was scanned")
    old = {a["name"]: (a["id"], a.get("digest")) for a in (before or {}).get("assets", [])}
    now = {n: (a["id"], a.get("digest")) for n, a in assets.items() if n not in snap.hashes}
    if now != old:
        raise Refused("the release carries assets other than the ones scanned and the ones it had before")
    if snap.notes and (rel.get("body") or "").replace("\r\n", "\n").strip() != snap.notes.read_text(encoding="utf-8").replace("\r\n", "\n").strip():
        raise Refused("the release notes are not the notes that were scanned")


def verify_public(rel: dict, snap: Snapshot) -> None:
    for a in rel["assets"]:
        if a["name"] in snap.hashes and fetch_sha(a["browser_download_url"]) != snap.hashes[a["name"]]:
            raise Refused("PUBLISHED BYTES DIFFER: a public download is not what was scanned")


def source_gate(snap: Snapshot, a) -> None:
    """Owner ruling 2026-12-25: an installer (by name, by its bytes, or by a manifest installer's sha256) is published only with --source-manifest and
    --source-groups, as a role installer of those groups under its asset name, after the source gate passed on the snapshot (privacy_scan.py
    stage_source_problems, the same check `privacy_scan.py stage` runs). Before anything is sent."""
    problems = privacy_scan.stage_source_problems(sorted(snap.files.items()), a.source_manifest, a.source_groups)
    for p in problems:
        print(f"SOURCE GATE REFUSED: {p}", file=sys.stderr)
    if problems:
        raise Refused("the source gate refused the set: nothing was sent")
    snap.unchanged()


def publish_github(a, where: Path) -> int:
    s = scanner(require=True)
    before = release_by_tag(a.repo, a.tag)
    if a.create and before is not None:
        raise Refused("the release already exists; releases and tags are never overwritten")
    if not a.create and before is None:
        raise Refused("there is no such release (use --create)")
    if a.create and not (a.target and a.title):
        raise Refused("--create needs --target and --title")
    snap = Snapshot(where, a.files, a.notes_file, a.title if a.create else None)
    clash = sorted(set(snap.hashes) & {x["name"] for x in (before or {}).get("assets", [])})
    if clash:
        raise Refused(f"{len(clash)} asset name(s) already exist on the release; nothing is overwritten")
    snap.scan(s)
    source_gate(snap, a)
    uploads = [str(p) for p in snap.files.values()]
    if a.create:
        args = ["release", "create", a.tag, "--repo", a.repo, "--draft", "--latest=false", "--target", a.target, "--title", a.title]
        args += ["--notes-file", str(snap.notes)] if snap.notes else ["--notes", ""]
        run("gh", *(args + (["--prerelease"] if a.prerelease else [])))
    if uploads:
        run("gh", "release", "upload", a.tag, *uploads, "--repo", a.repo)           # never --clobber
    snap.unchanged()
    if snap.notes and not a.create:
        run("gh", "release", "edit", a.tag, "--repo", a.repo, "--notes-file", str(snap.notes))
    rel = release_by_tag(a.repo, a.tag)
    verify_release(rel, snap, before)                                                # for --create this is before anything is public
    if a.create:
        run("gh", "release", "edit", a.tag, "--repo", a.repo, "--draft=false", "--latest" if a.latest else "--latest=false")
        rel = release_by_tag(a.repo, a.tag)
        verify_release(rel, snap, before)
    public = not rel.get("draft")
    if public:
        verify_public(rel, snap)
    receipt(a.receipt, {"target": "github", "repo": a.repo, "tag": a.tag, "release_id": rel["id"], "public": public,
                        "assets": [{"name": n, "sha256": h, "size": z, "asset_id": next(x["id"] for x in rel["assets"] if x["name"] == n)} for n, (h, z) in sorted(snap.hashes.items())],
                        "notes_sha256": snap.notes_sha, "denylist_terms": sum(r == "identity.denylist" for r, _, _ in s.identities),
                        "verified": ["api digests and sizes", "asset set", "notes"] + (["public downloads"] if public else [])})
    print(f"published and verified: {len(snap.hashes)} asset(s){' and the notes' if snap.notes else ''} on {a.tag}")
    return 0


# ------------------------------------------------------------------------------------------------------------------ object storage (R2)
def publish_r2(a, where: Path) -> int:
    s = scanner(require=True)
    if not a.prefix.endswith("/"):
        raise Refused("--prefix must end with /")
    snap = Snapshot(where, a.files, None, None)
    snap.scan(s)
    source_gate(snap, a)
    s3 = ["--endpoint-url", a.endpoint_url, "--no-cli-pager"]
    for name in snap.hashes:                                                          # every key is checked before the first write
        q = run("aws", "s3api", "head-object", "--bucket", a.bucket, "--key", a.prefix + name, *s3, ok=(0, 254, 255))
        if q.returncode == 0:
            raise Refused("a key already exists; nothing is overwritten and nothing was written")
        if "404" not in q.stderr and "Not Found" not in q.stderr:
            raise Refused("could not prove that a key does not exist; nothing was written")
    for name, p in snap.files.items():
        run("aws", "s3api", "put-object", "--bucket", a.bucket, "--key", a.prefix + name, "--body", str(p), "--if-none-match", "*", *s3)
    snap.unchanged()
    for name, want in snap.hashes.items():
        if fetch_sha(a.public_url.rstrip("/") + "/" + urllib.request.quote(a.prefix + name)) != want:
            raise Refused("PUBLISHED BYTES DIFFER: a public object is not what was scanned")
    receipt(a.receipt, {"target": "r2", "bucket": a.bucket, "assets": [{"key": a.prefix + n, "sha256": h, "size": z} for n, (h, z) in sorted(snap.hashes.items())],
                        "denylist_terms": sum(r == "identity.denylist" for r, _, _ in s.identities), "verified": ["public objects by sha256"]})
    print(f"published and verified: {len(snap.hashes)} object(s)")
    return 0


# ------------------------------------------------------------------------------------------------------------------ after publication
def _releases(repo: str, tag: str | None) -> list[dict]:
    if tag:
        return [json.loads(run("gh", "api", f"repos/{repo}/releases/tags/{tag}").stdout)]
    raw, out, i = run("gh", "api", "--paginate", f"repos/{repo}/releases?per_page=100").stdout, [], 0
    while i < len(raw.rstrip()):
        doc, i = json.JSONDecoder().raw_decode(raw, i)
        out += doc
        while i < len(raw) and raw[i] in " \r\n\t":
            i += 1
    return out


def _source_gate():
    gate = sys.modules.get("source_gate")
    if gate is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("source_gate", HERE / "source_gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        sys.modules["source_gate"] = gate
    return gate


def _download(asset: dict, p: Path) -> None:
    with urllib.request.urlopen(urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "release-check"}), timeout=900) as r, p.open("wb") as f:
        shutil.copyfileobj(r, f)


def verified_upstream_sources(rel: dict, d: Path, get_json=None, archive=None, download=_download) -> tuple[dict, dict, set, list]:
    """Which assets of a public release are upstream's own source bytes, proved the way publication proves them (release_manifest.py verbatim-sources,
    scripts/release/source_gate.py): (verified, listed, indexes, problems).

    indexes   the release's source indexes: every .json asset is downloaded into d (it stays there, and the caller scans those bytes like any
              asset) and is an index when its schema is a linux-bundle-sources index (packaging/sbom/ubuntu_sources.py) or an application-sources
              index (scripts/release/backfill_linux_sources.py). Recognised by content, not by name.
    listed    {asset name: index name}: every asset of the release an index lists as upstream source (an application-sources index's
              registry files; its git archives are our own commits and are not upstream source).
    verified  {asset name: sha256}: the listed files whose sha256 ubuntu_sources.verified_assets checks online against the upstream record (the
              sha256 Launchpad publishes for that exact source version, the AppImage runtime pins, crates.io's index, PyPI, the npm integrity).
              An npm tarball is anchored by its bytes, so those few assets are downloaded into d first.
    The caller sets an asset aside only when its name is in verified AND GitHub's digest of it is that sha256. Any failure (download, JSON, the
    upstream record) withholds only the files concerned: they are scanned like any asset."""
    try:
        gate = _source_gate()
    except Exception as e:                                        # noqa: BLE001 - the watch goes on; nothing is set aside, everything is scanned
        return {}, {}, set(), [f"the source gate could not be loaded ({type(e).__name__}): every asset is scanned"]
    src = gate.SRC
    kw = {k: v for k, v in (("get_json", get_json), ("archive", archive)) if v is not None}
    assets = {str(x.get("name")): x for x in rel.get("assets") or []}
    found = {}
    for name, x in assets.items():
        if not name.lower().endswith(".json") or "/" in name or name in (".", ".."):
            continue
        try:
            download(x, d / name)
            doc = json.loads((d / name).read_text(encoding="utf-8"))
        except Exception:                                         # noqa: BLE001 - not an index we can read: scanned as an asset, nothing set aside
            continue
        if isinstance(doc, dict) and doc.get("schema") in (src.SCHEMA, src.APP_SCHEMA):
            found[name] = doc
    verified, listed, probs = {}, {}, []
    for name, doc in sorted(found.items()):
        if doc["schema"] == src.APP_SCHEMA:
            doc = src.application_registry_index(doc)
        files = [f for p in doc.get("packages") or [] if isinstance(p, dict) for f in p.get("files") or [] if isinstance(f, dict)]
        for f in files:
            if str(f.get("asset")) in assets:
                listed.setdefault(str(f.get("asset")), name)
        try:
            for f in files:                                       # integrity-anchored files are checked on their bytes
                a = assets.get(str(f.get("asset")))
                if f.get("integrity") and a is not None and not (d / a["name"]).exists():
                    download(a, d / a["name"])
            good, bad = src.verified_assets(doc, directory=d, **kw)
        except Exception as e:                                    # noqa: BLE001
            good, bad = {}, [f"could not be checked ({type(e).__name__}: {str(e)[:200]})"]
        probs += [f"{name}: {b}" for b in bad]
        for asset, digest in good.items():
            if verified.get(asset, digest) != digest:
                probs.append(f"{name}: {asset}: another source index gives it another sha256")
                verified[asset] = None
            elif asset not in verified:
                verified[asset] = digest
    return {n: h for n, h in verified.items() if h and n not in found}, listed, set(found), probs


def _upstream_record() -> tuple:
    """(get_json, archive) for verified_upstream_sources, each remembering its answers for the run (two indexes of one release, and releases of
    one desktop version, list the same source packages). A failed request is not remembered."""
    try:
        src = _source_gate().SRC
    except Exception:                                             # noqa: BLE001 - verified_upstream_sources reports it per release
        return (None, None)
    import functools
    return functools.lru_cache(maxsize=None)(src._json), functools.lru_cache(maxsize=None)(src.git_archive)


def watch(a, where: Path) -> int:
    """Scan what is public now. Installers are downloaded and opened for the named release, and for releases changed within --full-within-hours."""
    refused, report = [], []
    loaded = scanner(require=a.require_denylist)       # ONCE: reading the denylist removes it from the environment. Fails before any download
    now =datetime.datetime.now(datetime.timezone.utc)
    releases = [r for r in _releases(a.repo, a.tag) if not r.get("draft")]
    upstream_record = _upstream_record()                   # one cache for the whole run: releases share source packages
    if not releases:
        raise Refused("there is no public release to scan: that is not a pass")
    for number, rel in enumerate(releases, 1):
        s = privacy_scan.Scanner(loaded.identities, loaded.passage, True, loaded.public)       # fresh findings, the same identities
        changed = max([rel.get("updated_at") or rel.get("published_at")] + [x.get("updated_at") or "" for x in rel["assets"]])
        full = bool(a.tag) or (now - datetime.datetime.fromisoformat(changed.replace("Z", "+00:00"))).total_seconds() <= a.full_within_hours * 3600
        d = where / f"release-{number}"
        d.mkdir()
        page = d / NOTES
        page.write_bytes(f"{rel.get('name') or ''}\n\n{rel.get('body') or ''}\n".encode("utf-8"))     # exact bytes: an exact pin (PX-1) is a hash of them
        s.scan_file(page, NOTES)
        # PX-1: the six old pages named in privacy_scan.NOTES_PINS, by tag + release id + page hash + line; nothing else is allowed, here or anywhere
        s.allow_pinned_notes(rel["tag_name"], rel.get("id"), page.read_bytes())
        skipped = verbatim = 0
        upstream, listed, indexes, unverified = verified_upstream_sources(rel, d, *upstream_record)
        for problem in unverified:
            print(f"source index not verified (its files are scanned like any other): {s.safe(problem)}")
        for asset in rel["assets"]:
            name = asset["name"]
            if "/" in name or name in (".", ".."):
                raise Refused("an asset name is not a file name")
            p = d / name
            if not full and name.lower().endswith(privacy_scan.INSTALLER_SUFFIXES):
                skipped += 1
                p.unlink(missing_ok=True)
                continue
            if name in upstream and asset.get("digest") == "sha256:" + upstream[name]:
                verbatim += 1        # listed by a source index of this release, GitHub's digest is the indexed sha256, verified upstream: not ours
                p.unlink(missing_ok=True)
                continue
            if name in listed:       # it claims to be upstream source and is not proved to be: a finding, and it is scanned
                s.add("source.not-verified-upstream", name)
            if not p.exists():
                _download(asset, p)
            if asset.get("digest") and "sha256:" + sha_file(p) != asset["digest"]:
                s.add("unscannable.download-differs-from-api-digest", name)
            s.scan_file(p, name)
            p.unlink()
        tag = s.safe(rel["tag_name"])
        print(f"== {tag}: {'all assets' if full else f'notes and non-installer assets ({skipped} installers not re-opened)'}"
              + (f"; {verbatim} of {len(listed)} files its source indexes list set aside as verified upstream source (not scanned)" if listed or verbatim else ""))
        bad = privacy_scan.print_report(s)
        report.append({"tag": tag, "full": full, "installers_skipped": skipped, "verbatim_sources_skipped": verbatim,
                       "source_index_files_listed": len(listed), "source_indexes": sorted(s.safe(n) for n in indexes), **s.report()})
        if bad:
            refused.append(tag)
    if a.json:
        a.json.write_text(json.dumps({"releases": report}, indent=1) + "\n", encoding="utf-8")
    if refused:
        print(f"::error::PUBLISHED DATA REFUSED by the privacy gate in {len(refused)} release(s): {', '.join(refused)}. It is public NOW. "
              "Tell the owner; do not replace or delete a published file without the owner's decision.")
        return 1
    print(f"privacy watch: {len(releases)} release(s) checked, no finding")
    return 0


def _command(argv) -> int:
    ap = privacy_scan._QuietParser(prog="publish.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=privacy_scan._QuietParser)
    gh = sub.add_parser("github")
    gh.add_argument("--repo", required=True)
    gh.add_argument("--tag", required=True)
    gh.add_argument("--create", action="store_true")
    gh.add_argument("--target")
    gh.add_argument("--title")
    gh.add_argument("--latest", action="store_true")
    gh.add_argument("--prerelease", action="store_true")
    gh.add_argument("--notes-file", type=Path)
    r2 = sub.add_parser("r2")
    for flag in ("--bucket", "--prefix", "--endpoint-url", "--public-url"):
        r2.add_argument(flag, required=True)
    for p in (gh, r2):
        p.add_argument("--receipt", type=Path, required=True)
        p.add_argument("--source-manifest", type=Path, help="the release manifest: required when an installer is published (the source gate runs on it first)")
        p.add_argument("--source-groups", help="the manifest's groups of the files published, comma-separated")
        p.add_argument("files", nargs="*")
    w = sub.add_parser("watch")
    w.add_argument("--repo", required=True)
    w.add_argument("--tag")
    w.add_argument("--full-within-hours", type=float, default=48)
    w.add_argument("--require-denylist", action="store_true")
    w.add_argument("--json", type=Path)
    a = ap.parse_args(argv)
    if getattr(a, "receipt", None) and a.receipt.exists():
        raise Refused("the receipt file exists; every publication gets a new one")
    with tempfile.TemporaryDirectory(prefix="publish-") as t:
        return {"github": publish_github, "r2": publish_r2, "watch": watch}[a.cmd](a, Path(t))


def main(argv=None) -> int:
    try:
        return _command(argv)
    except (Refused, privacy_scan.ConfigError) as e:
        print(f"publish: REFUSED: {e}", file=sys.stderr)
        return 1
    except (SystemExit, KeyboardInterrupt):
        raise
    except BaseException as e:  # noqa: BLE001 - an error text can quote a path or a name
        print(f"publish: REFUSED: internal error ({type(e).__name__}); check what was published before trying again", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.excepthook = lambda kind, value, trace: print(f"publish: internal error ({kind.__name__})", file=sys.stderr)
    sys.unraisablehook = lambda unraisable: None
    sys.exit(main())
