"""Recommendations to draft pull requests on the site's own repository.

The loop's rule stays: the change is made in the site's repository, by a person or an agent, and ``radar.verify_change`` refuses to
call it done until the live site says so. This module only puts the week's recommendations where that work happens: one draft pull
request per domain on the repository the registry names, carrying a file under ``.market-intelligence/recommendations/`` with every
item, its evidence and the checks that will show it was done.

* Only a list that proposes changes (``plan_kind == "changes"``) opens a pull request; information alone does not.
* The branch is named after the list's digest, so the same list never opens a second pull request.
* The pull request is a draft. Nothing here merges, approves, enables auto-merge or pushes to the base branch; a test asserts it.
* ``dry_run`` does everything locally against a clone (or a fake repository) and reports the command it would have run.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

RECS_DIR = ".market-intelligence/recommendations"
BOT_NAME = "market-intelligence"
BOT_EMAIL = "market-intelligence@users.noreply.github.com"
FOOTER = "Opened by the weekly Market Intelligence workflow (agentic-os apps/market-radar/seo_weekly.py)."
Runner = Callable[[Sequence[str], Optional[str], Optional[Dict[str, str]]], "subprocess.CompletedProcess[str]"]


def _run(cmd: Sequence[str], cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(list(cmd), cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=300)


def branch_name(domain: str, digest: str) -> str:
    return f"market-intelligence/{domain}-{digest[:12]}"


def render(domain: str, recs: dict, *, date: str, extras: Optional[dict] = None) -> str:
    """The recommendations file: every item with why, pages, evidence and checks; then information for review."""
    lines = [f"# Market Intelligence recommendations for {domain} ({date})", "",
             f"Digest `{recs['digest']}`. Produced by the weekly Market Intelligence audit (read-only GET requests to the live site).",
             "Each item lists the machine checks that show it is done; the next audit re-runs them on the live site.", ""]
    for it in recs["items"]:
        if not it.get("checks"):
            continue
        lines += [f"## {it['id']}: {it['title']}", "", f"Severity: {it['severity']}. Why: {it.get('why') or 'see evidence'}.", ""]
        if it.get("pages"):
            lines += ["Pages: " + ", ".join(f"`{p}`" for p in it["pages"]), ""]
        lines += ["Evidence: " + ", ".join(f"`{e}`" for e in it["evidence_refs"][:20]), "", "Done when these checks pass:", ""]
        lines += [f"- `{json.dumps(c, sort_keys=True)}`" for c in it["checks"][:20]] + [""]
    info = [it for it in recs["items"] if not it.get("checks")]
    if info:
        lines += ["## Information (no change proposed)", ""] + [f"- {it['title']}" for it in info] + [""]
    gaps = (extras or {}).get("content_gap_candidates") or []
    if gaps:
        lines += ["## Content-gap candidates for a person to review", "",
                  "Each rests on a measured fact; the embedding relevance beside it is uncalibrated. These are questions, not instructions.", ""]
        lines += [f"- \"{g['query']}\": {'; '.join(g['reasons'])} (embedding relevance {g['best_relevance']}, model {g['model_id']}, "
                  f"version {g['version']})" for g in gaps] + [""]
    return "\n".join(lines)


def pr_body(domain: str, recs: dict, *, date: str, path: str) -> str:
    changes = [it for it in recs["items"] if it.get("checks")]
    return "\n".join([
        f"Weekly Market Intelligence audit of https://{domain} ({date}): {len(changes)} recommendation(s) that propose a change.",
        "", f"The full list, with evidence and the checks that will show each item is done, is in `{path}`.", "",
        *[f"- **{it['id']}** ({it['severity']}): {it['title']}" for it in changes], "",
        "This pull request is a draft and carries only the recommendations. Implement the changes on this branch (or close it), run the "
        "site's own checks, and merge by hand. The next weekly audit re-tests every check against the live site.", "",
        f"List digest: `{recs['digest']}`", "", FOOTER])


@dataclass
class PullRequestPlan:
    domain: str
    repo: str
    base: str
    branch: str
    title: str
    body: str
    file_path: str
    file_content: str
    draft: bool = True
    commands: List[List[str]] = field(default_factory=list)
    outcome: str = "planned"
    url: str = ""
    detail: str = ""

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("domain", "repo", "base", "branch", "title", "file_path", "draft", "outcome", "url", "detail", "commands")}


def plan(entry: Dict[str, Any], recs: dict, *, date: str, extras: Optional[dict] = None) -> Optional[PullRequestPlan]:
    """The pull request a list of recommendations asks for; None when the list proposes no change."""
    if recs.get("plan_kind") != "changes":
        return None
    changes = sum(1 for it in recs["items"] if it.get("checks"))
    path = f"{RECS_DIR}/{date}-{recs['digest'][:12]}.md"
    return PullRequestPlan(domain=entry["domain"], repo=entry["repo"], base=entry["base_branch"], branch=branch_name(entry["domain"], recs["digest"]),
                           title=f"Market Intelligence: {changes} SEO recommendation(s) for {entry['domain']} ({date})",
                           body=pr_body(entry["domain"], recs, date=date, path=path), file_path=path,
                           file_content=render(entry["domain"], recs, date=date, extras=extras))


def _git(*args: str) -> List[str]:
    return ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args]


def open_draft(p: PullRequestPlan, *, dry_run: bool = True, clone_from: Optional[str] = None, runner: Runner = _run,
               env: Optional[Dict[str, str]] = None, workdir: Optional[str] = None) -> PullRequestPlan:
    """Open the draft pull request (or, with ``dry_run``, prepare the branch locally and stop before anything leaves the machine).

    ``clone_from`` is the repository to clone: a local path (tests, dry runs) or None for ``https://github.com/<repo>.git``.
    ``env`` carries ``GH_TOKEN`` for a real run; it is passed to the commands and never written anywhere."""
    run_env = {**{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}, **(env or {})}
    run_env.update({"GIT_AUTHOR_NAME": BOT_NAME, "GIT_AUTHOR_EMAIL": BOT_EMAIL, "GIT_COMMITTER_NAME": BOT_NAME, "GIT_COMMITTER_EMAIL": BOT_EMAIL,
                    "GIT_TERMINAL_PROMPT": "0"})
    if not dry_run:
        existing = runner(["gh", "pr", "list", "-R", p.repo, "--head", p.branch, "--state", "all", "--json", "url", "-q", ".[0].url"], None, run_env)
        p.commands.append(["gh", "pr", "list", "-R", p.repo, "--head", p.branch, "--state", "all"])
        if existing.returncode != 0:
            p.outcome, p.detail = "error", "could not list pull requests: " + (existing.stderr or "").strip()[:300]
            return p
        if existing.stdout.strip():
            p.outcome, p.url, p.detail = "exists", existing.stdout.strip(), "a pull request for this list already exists"
            return p
    tmp = workdir or tempfile.mkdtemp(prefix="mi-pr-")
    Path(tmp).mkdir(parents=True, exist_ok=True)
    repo_dir = str(Path(tmp) / "repo")
    try:
        source = clone_from or f"https://github.com/{p.repo}.git"
        steps = [
            (_git("clone", "--quiet", "--depth", "1", "--branch", p.base, source, repo_dir), tmp),
            (_git("checkout", "-q", "-b", p.branch), repo_dir),
        ]
        for cmd, cwd in steps:
            p.commands.append(cmd)
            r = runner(cmd, cwd, run_env)
            if r.returncode != 0:
                p.outcome, p.detail = "error", f"git {cmd[5]} failed: {(r.stderr or '').strip()[:300]}"
                return p
        target = Path(repo_dir) / p.file_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(p.file_content, encoding="utf-8")
        for cmd in (_git("add", "--", p.file_path), _git("commit", "-q", "-m", p.title + "\n\n" + FOOTER)):
            p.commands.append(cmd)
            r = runner(cmd, repo_dir, run_env)
            if r.returncode != 0:
                p.outcome, p.detail = "error", f"git {cmd[5]} failed: {(r.stderr or '').strip()[:300]}"
                return p
        push = _git("push", "--quiet", "origin", f"HEAD:refs/heads/{p.branch}")
        create = ["gh", "pr", "create", "-R", p.repo, "--draft", "--base", p.base, "--head", p.branch, "--title", p.title, "--body", p.body]
        if dry_run:
            p.commands += [push, create]
            p.outcome, p.detail = "dry_run", f"branch {p.branch} prepared locally with {p.file_path}; nothing was pushed"
            return p
        for cmd, cwd in ((push, repo_dir), (create, repo_dir)):
            p.commands.append(cmd)
            r = runner(cmd, cwd, run_env)
            if r.returncode != 0:
                p.outcome, p.detail = "error", f"{cmd[0]} {'push' if cmd[0] == 'git' else 'pr create'} failed: {(r.stderr or '').strip()[:300]}"
                return p
            if cmd is create:
                p.url = (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else ""
        p.outcome = "opened"
        return p
    finally:
        if workdir is None:
            shutil.rmtree(tmp, ignore_errors=True)


__all__ = ["PullRequestPlan", "plan", "open_draft", "render", "pr_body", "branch_name", "RECS_DIR"]
