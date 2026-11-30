"""The rules that need the repository's history: the commit exists and is public, the evidence exists at its commit, and release inclusion.

Release inclusion is DERIVED, never typed: a record's releases[] are the published releases whose tagged commit has the record's commit as an ancestor
(`git merge-base --is-ancestor <record commit> <release commit>`). The published releases are the non-draft, non-prerelease GitHub releases, read from
the committed list releases.json (which `refresh-releases` writes from `gh api`).
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from . import RELEASES_FILE, RELEASES_SCHEMA_ID, ROOT
from .records import SHA40, load_yaml, strip_meta

PUBLIC_REF_PREFIXES = ("refs/remotes/origin/", "refs/tags/")


def git(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, input=stdin)


def commit_exists(repo: Path, sha: str) -> bool:
    return bool(SHA40.match(sha)) and git(repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def public_refs_containing(repo: Path, sha: str) -> list[str]:
    """The public refs that contain the commit, sorted: branches pushed to origin, tags, and pull request heads (fetched as origin/pull/<n>)."""
    out = git(repo, "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/remotes/origin", "refs/tags")
    if out.returncode != 0:
        return []
    return sorted(r for r in out.stdout.split() if r.startswith(PUBLIC_REF_PREFIXES) and r != "refs/remotes/origin/HEAD")


def path_exists_at(repo: Path, sha: str, path: str) -> bool:
    return git(repo, "cat-file", "-e", f"{sha}:{path}").returncode == 0


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def validate_git(records: list[dict[str, Any]], repo: Path = ROOT) -> list[str]:
    """Fail closed: a commit that is absent, or on no public ref, or an evidence path absent at its commit, is an error."""
    errs: list[str] = []
    cache: dict[str, str | None] = {}

    def public_problem(sha: str) -> str | None:
        if sha not in cache:
            if not commit_exists(repo, sha):
                cache[sha] = "does not exist in this repository (fetch all branches and tags)"
            elif not public_refs_containing(repo, sha):
                cache[sha] = "is not an ancestor of any public ref (a branch on origin, a tag, or a pull request head)"
            else:
                cache[sha] = None
        return cache[sha]

    for rec in records:
        rid = rec.get("id", "?")
        impl = rec.get("implementation") if isinstance(rec.get("implementation"), dict) else {}
        sha = impl.get("commit")
        if not (isinstance(sha, str) and SHA40.match(sha)):
            continue  # reported by the structural rules
        problem = public_problem(sha)
        if problem:
            errs.append(f"{rid}: implementation.commit {sha[:12]} {problem}")
            continue
        comp = rec.get("component") if isinstance(rec.get("component"), dict) else {}
        for p in list(comp.get("paths") or []) + list(rec.get("exercised_paths") or []):
            if isinstance(p, str) and not path_exists_at(repo, sha, p):
                errs.append(f"{rid}: {p} does not exist at implementation.commit {sha[:12]}")
        for i, ev in enumerate(rec.get("evidence") or []):
            if not isinstance(ev, dict) or ev.get("kind") == "ci-run":
                continue
            esha, path = ev.get("commit"), ev.get("path")
            if not (isinstance(esha, str) and isinstance(path, str) and SHA40.match(esha)):
                continue
            problem = public_problem(esha)
            if problem:
                errs.append(f"{rid}: evidence[{i}] commit {esha[:12]} {problem}")
            elif not path_exists_at(repo, esha, path):
                errs.append(f"{rid}: evidence[{i}] {path} does not exist at {esha[:12]}")
    return errs


# ---------------------------------------------------------------------------------------------------------------- releases


def load_releases(path: Path = RELEASES_FILE) -> tuple[dict[str, Any], list[str]]:
    errs: list[str] = []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, [f"{path.name}: cannot be read ({exc.__class__.__name__})"]
    if doc.get("schema") != RELEASES_SCHEMA_ID:
        errs.append(f"{path.name}: schema must be {RELEASES_SCHEMA_ID}")
    if not isinstance(doc.get("releases"), list):
        return doc, errs + [f"{path.name}: releases must be a list"]
    seen = set()
    for i, r in enumerate(doc["releases"]):
        if not isinstance(r, dict) or set(r) != {"tag", "commit", "published_at"}:
            errs.append(f"{path.name}: releases[{i}] needs exactly tag, commit and published_at (drafts and prereleases are not listed)")
            continue
        if not SHA40.match(str(r["commit"])):
            errs.append(f"{path.name}: releases[{i}].commit must be a full commit")
        if r["tag"] in seen:
            errs.append(f"{path.name}: tag {r['tag']} listed twice")
        seen.add(r["tag"])
    return doc, errs


def derive_releases(record: dict[str, Any], releases: list[dict[str, Any]], repo: Path = ROOT) -> list[str]:
    """Tags of the published releases that contain the record's commit, in the order of the releases list."""
    sha = record["implementation"]["commit"]
    return [r["tag"] for r in releases if is_ancestor(repo, sha, r["commit"])]


# ---------------------------------------------------------------------------------------------------------------- promotion


FROZEN_FIELDS = (
    ("class",), ("run",), ("service",), ("implementation", "commit"), ("implementation", "ref"), ("connector",),
    ("component",), ("operations",), ("data",), ("evidence",),
)


def _dig(d: Any, path: tuple[str, ...]) -> Any:
    for p in path:
        d = d.get(p) if isinstance(d, dict) else None
    return d


def validate_immutable(records: list[dict[str, Any]], base: str, repo: Path = ROOT, records_rel: str = "qualification/integrations/records") -> list[str]:
    """A record already on `base` keeps its class, run, service, commit, component, operations and evidence.

    A class moves only when a NEW record with its own run is added. Wording (limitations, public_text, simulated) may be corrected in place. A record
    that exists on base may not be deleted.
    """
    listing = git(repo, "ls-tree", "-r", "--name-only", base, "--", records_rel)
    if listing.returncode != 0:
        return [f"cannot read {records_rel} at {base}: {listing.stderr.strip() or 'unknown ref'}"]
    errs: list[str] = []
    current = {r.get("id"): r for r in records}
    for name in listing.stdout.split():
        if not name.endswith(".yaml"):
            continue
        shown = git(repo, "show", f"{base}:{name}")
        if shown.returncode != 0:
            continue
        old = strip_meta(load_yaml(shown.stdout) or {})
        rid = old.get("id")
        if rid not in current:
            errs.append(f"{rid}: exists on {base} and was removed; a record is history and is superseded by a new record, not deleted")
            continue
        new = strip_meta(current[rid])
        for field in FROZEN_FIELDS:
            if _dig(old, field) != _dig(new, field):
                errs.append(f"{rid}: {'.'.join(field)} changed after the record was merged; add a new record with its own run instead")
    return errs
