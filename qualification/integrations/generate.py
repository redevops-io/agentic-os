"""Generated artifacts: the combined JSON snapshot, the legacy integration_status.yaml view, and the committed list of published releases.

Nothing here is hand-edited. The snapshot is deterministic: the same records, the same releases list and the same git history give identical bytes
(sorted records, sorted keys, no timestamps, no host or path information).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import yaml

from . import GENERATOR, RECORDS_DIR, RELEASES_FILE, RELEASES_SCHEMA_ID, REPOSITORY, ROOT, SCHEMA_ID, SNAPSHOT_SCHEMA_ID
from .gitcheck import derive_releases, git, load_releases
from .records import load_records, strip_meta, validate_set


def canonical(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_snapshot(records: list[dict[str, Any]], releases_doc: dict[str, Any], repo: Path = ROOT, stamp_head: bool = False) -> dict[str, Any]:
    """The combined snapshot. releases[] and in_published_release are derived here from git ancestry against the committed releases list."""
    clean = sorted((strip_meta(r) for r in records), key=lambda r: r["id"])
    releases = releases_doc["releases"]
    out_records = []
    for rec in clean:
        derived = derive_releases(rec, releases, repo)
        item = json.loads(json.dumps(rec))  # deep copy of plain data
        item["implementation"]["releases"] = derived
        item["implementation"]["in_published_release"] = bool(derived)
        out_records.append(item)
    head = None
    if stamp_head:
        res = git(repo, "rev-parse", "HEAD")
        head = res.stdout.strip() if res.returncode == 0 else None
    return {
        "schema": SNAPSHOT_SCHEMA_ID,
        "record_schema": SCHEMA_ID,
        "generator": GENERATOR,
        "generated": "by `python -m qualification.integrations generate`; never edited by hand",
        "source": {
            "repository": REPOSITORY,
            "git_head": head,
            "record_count": len(clean),
            "records_sha256": sha256_text(canonical(clean)),
            "releases_list": {
                "file": "qualification/integrations/releases.json",
                "sha256": sha256_text(canonical(releases_doc)),
                "published_releases": releases,
            },
            "release_rule": "implementation.releases lists every published (non-draft, non-prerelease) release whose tagged commit has implementation.commit as an ancestor",
        },
        "records": out_records,
    }


def render_snapshot(records_dir: Path = RECORDS_DIR, releases_file: Path = RELEASES_FILE, repo: Path = ROOT, stamp_head: bool = False) -> tuple[str, list[str]]:
    """(snapshot text, errors). Errors in the records or in the releases list stop generation: nothing is written from an invalid set."""
    records, errs = load_records(records_dir)
    errs += validate_set(records)
    releases_doc, rerrs = load_releases(releases_file)
    errs += rerrs
    if errs:
        return "", errs
    return canonical(build_snapshot(records, releases_doc, repo, stamp_head)), []


# ---------------------------------------------------------------------------------------------------------------- legacy view

STATUS_HEADER = """# Integration status by provider and aspect: how far each claim has actually been tested.
# GENERATED from qualification/integrations/records/ by `python -m qualification.integrations generate --status-view <path>`. Do not edit by hand:
# a class moves only when a new record with its own run is added there (docs/integrations/QUALIFICATION_MANIFEST.md).
#
# Classes:
#   fixture-tested          tested against fixtures, simulators or canned responses in this repository
#   real-service-tested     exercised in a recorded run against a real service (a self-hosted core, a provider API) with synthetic data
#   provider-sandbox-tested exercised in a recorded run against the provider's own sandbox or test environment
#   production-verified     recorded evidence of real production use
contract_version: integration-status/v1
classes: [fixture-tested, real-service-tested, provider-sandbox-tested, production-verified]
items:
"""


def status_item(rec: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {"provider": rec["connector"], "aspect": rec["id"], "class": rec["class"]}
    ops = sorted({op["access"] for op in rec.get("operations") or []})
    if ops:
        item["operations"] = ops
    svc = rec.get("service")
    if svc:
        item["service"] = f"{svc['product']} {svc['version']} ({svc['edition']}, {svc['deployment']})"
    if rec.get("run"):
        item["recorded_run"] = rec["run"]["id"]
    item["evidence"] = [ev.get("path") or ev["url"] for ev in rec["evidence"]]
    item["note"] = rec["public_text"]["verified"]
    return item


def render_status_view(records: list[dict[str, Any]]) -> str:
    lines = [STATUS_HEADER]
    for rec in sorted((strip_meta(r) for r in records), key=lambda r: (r["connector"], r["id"])):
        flow = yaml.safe_dump(status_item(rec), default_flow_style=True, width=10**6, sort_keys=False, allow_unicode=True).strip()
        lines.append(f"  - {flow}\n")
    return "".join(lines)


# ---------------------------------------------------------------------------------------------------------------- releases list


def fetch_published_releases(repo_name: str = REPOSITORY, git_repo: Path = ROOT) -> dict[str, Any]:
    """Read the releases from GitHub (needs `gh`, and a token only if the repository were private) and resolve each tag to its commit locally.

    Drafts and prereleases are dropped. A published tag that is not present locally is an error: fetch tags first.
    """
    res = subprocess.run(
        ["gh", "api", f"repos/{repo_name}/releases", "--paginate", "--jq", ".[] | [.tag_name, .draft, .prerelease, .published_at] | @tsv"],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"gh api failed: {res.stderr.strip()[:300]}")
    releases, excluded = [], 0
    for line in res.stdout.splitlines():
        tag, draft, pre, published = line.split("\t")
        if draft == "true" or pre == "true":
            excluded += 1
            continue
        got = git(git_repo, "rev-parse", "--verify", "-q", f"refs/tags/{tag}^{{commit}}")
        if got.returncode != 0:
            raise RuntimeError(f"release tag {tag} is not present locally: run `git fetch --tags origin` first")
        releases.append({"tag": tag, "commit": got.stdout.strip(), "published_at": published})
    releases.sort(key=lambda r: (r["published_at"], r["tag"]))
    return {
        "schema": RELEASES_SCHEMA_ID,
        "repository": repo_name,
        "source": "GitHub releases (gh api); drafts and prereleases are not listed; each tag is resolved to its commit",
        "excluded_drafts_and_prereleases": excluded,
        "releases": releases,
    }
