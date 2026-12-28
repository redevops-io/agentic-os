"""Command line: python -m qualification.integrations <validate|generate|refresh-releases|import-status> ..."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import RECORDS_DIR, RELEASES_FILE, ROOT, SNAPSHOT_FILE
from .generate import canonical, fetch_published_releases, render_snapshot, render_status_view
from .gitcheck import load_releases, validate_git, validate_immutable, validate_releases_git
from .importer import plan, write_records
from .records import load_records, strip_meta, validate_set


def _report(errors: list[str]) -> int:
    for e in errors:
        print(f"ERROR {e}", file=sys.stderr)
    return 1 if errors else 0


def cmd_validate(a: argparse.Namespace) -> int:
    records, errs = load_records(RECORDS_DIR)
    errs += validate_set(records)
    if a.git:
        errs += validate_git(records, ROOT)
        doc, rerrs = load_releases(RELEASES_FILE)
        errs += rerrs + (validate_releases_git(doc, ROOT) if not rerrs else [])
    if a.base:
        errs += validate_immutable(records, a.base, ROOT)
    if a.check_snapshot:
        text, gerrs = render_snapshot()
        errs += gerrs
        if not gerrs and (not SNAPSHOT_FILE.exists() or SNAPSHOT_FILE.read_text(encoding="utf-8") != text):
            errs.append("snapshot.json is not what the generator produces from the records and the releases list: run `python -m qualification.integrations generate`")
    if not errs:
        print(f"ok: {len(records)} records" + (" (git rules checked)" if a.git else " (structure only; --git checks commits and evidence)"))
    return _report(errs)


def cmd_generate(a: argparse.Namespace) -> int:
    text, errs = render_snapshot(stamp_head=a.stamp_head)
    if errs:
        return _report(errs)
    out = Path(a.snapshot) if a.snapshot else SNAPSHOT_FILE
    out.write_text(text, encoding="utf-8")
    print(f"wrote {out}")
    if a.status_view:
        records, _ = load_records(RECORDS_DIR)
        Path(a.status_view).write_text(render_status_view(records), encoding="utf-8")
        print(f"wrote {a.status_view}")
    return 0


def cmd_refresh(a: argparse.Namespace) -> int:
    try:
        doc = fetch_published_releases()
    except RuntimeError as exc:
        return _report([str(exc)])
    RELEASES_FILE.write_text(canonical(doc), encoding="utf-8")
    _, errs = load_releases(RELEASES_FILE)
    unknown = [r["tag"] for r in doc["releases"] if not r["build_commit"]]
    print(f"wrote {RELEASES_FILE} ({len(doc['releases'])} published releases, {doc['excluded_drafts_and_prereleases']} drafts/prereleases left out"
          + (f"; build commit unknown, nothing derived from: {', '.join(unknown)}" if unknown else "") + ")")
    return _report(errs)


def cmd_import(a: argparse.Namespace) -> int:
    existing = {r.get("id") for r in load_records(RECORDS_DIR)[0]}
    rc = 0
    for ref in a.ref:
        try:
            p = plan(ref, ROOT, existing)
        except ValueError as exc:
            print(f"ERROR {exc}", file=sys.stderr)
            rc = 1
            continue
        print(f"{ref} @ {p['commit'][:12]}: {p['items']} items, {len(p['records'])} importable, {len(p['skipped'])} left out")
        if a.verbose:
            for label, why in p["skipped"]:
                print(f"    left out {label}: {why}")
        if a.write:
            for path in write_records(p["records"]):
                print(f"    wrote {path.relative_to(ROOT)}")
        existing |= {r["id"] for r in p["records"]}  # a later ref only adds what an earlier one did not
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m qualification.integrations")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="check every record (add --git for commit, evidence and history rules)")
    v.add_argument("--git", action="store_true", help="needs a full clone with all branches and tags fetched")
    v.add_argument("--base", help="a ref (for example origin/main): records already there may not change class, run, service, commit or evidence")
    v.add_argument("--check-snapshot", action="store_true", help="the committed snapshot must be exactly what the generator produces")
    v.set_defaults(func=cmd_validate)
    g = sub.add_parser("generate", help="write the combined snapshot (and optionally the legacy integration_status.yaml view)")
    g.add_argument("--snapshot", help="output path (default: qualification/integrations/snapshot.json)")
    g.add_argument("--status-view", help="also write the generated integration_status.yaml view to this path")
    g.add_argument("--stamp-head", action="store_true", help="record the current git HEAD in source.git_head (for outputs that are not committed)")
    g.set_defaults(func=cmd_generate)
    r = sub.add_parser("refresh-releases", help="rewrite releases.json from `gh api` (published, non-draft, non-prerelease releases only)")
    r.set_defaults(func=cmd_refresh)
    i = sub.add_parser("import-status", help="migration: records from a branch's integration_status.yaml (dry run unless --write)")
    i.add_argument("ref", nargs="+", help="for example origin/feat/int-w2-chatwoot")
    i.add_argument("--write", action="store_true")
    i.add_argument("--verbose", "-v", action="store_true")
    i.set_defaults(func=cmd_import)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
