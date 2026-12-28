"""The rules that need the repository's history: the commit exists and is public, the evidence exists at its commit, and release inclusion.

Release inclusion is DERIVED, never typed. For each published release (non-draft, non-prerelease, from the committed list releases.json) whose BUILD commit
has the record's commit as an ancestor (`git merge-base --is-ancestor`), the entry says how the tested files stand in that build:
  tested-files-unchanged       the record's exercised paths are byte-identical in the build
  contains-commit-files-changed  the build contains the commit but those paths changed after it
The build commit is what the release was built from: the tag's commit for a source release, the signed manifest's release_commit for a desktop release
(whose tag can be later than the build). `ships_component` says whether that release line ships the tested files at all.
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

RELATIONS = ("tested-files-unchanged", "contains-commit-files-changed")
RELEASE_KEYS = {"tag", "line", "tag_commit", "build_commit", "release_tree", "published_at"}


def load_releases(path: Path = RELEASES_FILE) -> tuple[dict[str, Any], list[str]]:
    errs: list[str] = []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, [f"{path.name}: cannot be read ({exc.__class__.__name__})"]
    if doc.get("schema") != RELEASES_SCHEMA_ID:
        errs.append(f"{path.name}: schema must be {RELEASES_SCHEMA_ID}")
    lines = doc.get("lines")
    if not (isinstance(lines, dict) and lines and all(isinstance(v, dict) and isinstance(v.get("ships"), list) for v in lines.values())):
        errs.append(f"{path.name}: lines must say, for each release line, which paths it ships")
        lines = {}
    if not isinstance(doc.get("releases"), list):
        return doc, errs + [f"{path.name}: releases must be a list"]
    seen = set()
    for i, r in enumerate(doc["releases"]):
        if not isinstance(r, dict) or set(r) != RELEASE_KEYS:
            errs.append(f"{path.name}: releases[{i}] needs exactly {', '.join(sorted(RELEASE_KEYS))} (drafts and prereleases are not listed)")
            continue
        if r["line"] not in lines:
            errs.append(f"{path.name}: {r['tag']} is on line {r['line']}, which lines does not describe")
        for key in ("tag_commit", "build_commit"):
            if r[key] is not None and not SHA40.match(str(r[key])):
                errs.append(f"{path.name}: {r['tag']}.{key} must be a full commit or null (null: the build commit could not be established, so nothing is derived from the release)")
        if not SHA40.match(str(r["tag_commit"])):
            errs.append(f"{path.name}: {r['tag']}.tag_commit must be a full commit")
        if r["tag"] in seen:
            errs.append(f"{path.name}: tag {r['tag']} listed twice")
        seen.add(r["tag"])
    return doc, errs


def validate_releases_git(doc: dict[str, Any], repo: Path = ROOT) -> list[str]:
    """Each build commit exists, and where the signed manifest named a tree, the build commit has that tree."""
    errs = []
    for r in doc.get("releases", []):
        bc = r.get("build_commit")
        if not bc:
            continue
        if not commit_exists(repo, bc):
            errs.append(f"releases.json: {r['tag']} build commit {bc[:12]} does not exist in this repository (fetch all branches and tags)")
        elif r.get("release_tree") and git(repo, "rev-parse", f"{bc}^{{tree}}").stdout.strip() != r["release_tree"]:
            errs.append(f"releases.json: {r['tag']} build commit {bc[:12]} does not have the tree {r['release_tree'][:12]} its signed manifest names")
    return errs


def ships(line: dict[str, Any], paths: list[str]) -> bool:
    """True when the line ships every one of the paths. An empty ships list means the line's contents are not established: it ships nothing here."""
    prefixes = line.get("ships") or []
    return bool(paths) and all("*" in prefixes or any(p == x or p.startswith(x if x.endswith("/") else x + "/") for x in prefixes) for p in paths)


def tested_paths(record: dict[str, Any]) -> list[str]:
    return list(record.get("exercised_paths") or record["component"]["paths"])


def paths_unchanged(repo: Path, old: str, new: str, paths: list[str]) -> bool:
    """True only when every path exists at the record's commit and is byte-identical in the build. (`git diff --quiet` alone calls a path that exists in
    neither commit "unchanged", which would be a claim about nothing.)"""
    if not paths or not all(path_exists_at(repo, old, p) for p in paths):
        return False
    return git(repo, "diff", "--quiet", "--no-renames", old, new, "--", *paths).returncode == 0


def derive_releases(record: dict[str, Any], releases_doc: dict[str, Any], repo: Path = ROOT) -> list[dict[str, Any]]:
    """The published releases that contain the record's commit, each with how the tested files stand there.

    Entries are {tag, line, relation, ships_component}. A record about published images derives nothing (its identity is the image digests). A release
    whose build commit is unknown is left out rather than guessed.
    """
    if record.get("subject") == "published-images":
        return []
    sha = record["implementation"]["commit"]
    paths = tested_paths(record)
    out = []
    for r in releases_doc["releases"]:
        build = r.get("build_commit")
        if not build or not is_ancestor(repo, sha, build):
            continue
        unchanged = paths_unchanged(repo, sha, build, paths)
        out.append({
            "tag": r["tag"], "line": r["line"],
            "relation": RELATIONS[0] if unchanged else RELATIONS[1],
            "ships_component": ships(releases_doc["lines"][r["line"]], paths),
        })
    return out


def in_published_release(record: dict[str, Any], derived: list[dict[str, Any]]) -> bool | None:
    """True only for tested-files-unchanged in a line that ships the component; null for a record whose identity is published images."""
    if record.get("subject") == "published-images":
        return None
    return any(d["relation"] == RELATIONS[0] and d["ships_component"] for d in derived)


# ---------------------------------------------------------------------------------------------------------------- promotion

# Everything that bears on a claim is frozen once a record is on the base branch. Only ADDING entries to limitations and simulated is allowed (each can
# only make the claim weaker), and a record is never deleted. A class moves, a run changes, a simulated thing goes away or end_to_end turns true only
# through a NEW record with its own run.
FROZEN_FIELDS = (
    ("schema",), ("id",), ("connector",), ("component",), ("operations",), ("implementation",), ("service",), ("subject",), ("class",), ("run",),
    ("data",), ("evidence",), ("exercised_paths",), ("qualifies_product_adapter",), ("end_to_end",), ("providers",), ("public_text",),
)
ADD_ONLY_FIELDS = (("simulated",), ("limitations",))


def _dig(d: Any, path: tuple[str, ...]) -> Any:
    for p in path:
        d = d.get(p) if isinstance(d, dict) else None
    return d


def validate_immutable(records: list[dict[str, Any]], base: str, repo: Path = ROOT, records_rel: str = "qualification/integrations/records") -> list[str]:
    """A record already on `base` may not change what it claims; limitations and simulated may only gain entries; it may not be deleted."""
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
        for key in sorted((set(old) | set(new)) - {f[0] for f in FROZEN_FIELDS} - {f[0] for f in ADD_ONLY_FIELDS}):
            errs.append(f"{rid}: field {key} is not one the manifest allows to change or appear after the record was merged")
        for field in FROZEN_FIELDS:
            if _dig(old, field) != _dig(new, field):
                errs.append(f"{rid}: {'.'.join(field)} changed after the record was merged; add a new record with its own run instead")
        for field in ADD_ONLY_FIELDS:
            before, after = _dig(old, field) or [], _dig(new, field) or []
            gone = [x for x in before if x not in after]
            if gone:
                errs.append(f"{rid}: {'.'.join(field)} lost an entry ({gone[0][:60]!r}...): entries can be added, never removed; add a new record with its own run instead")
    return errs
