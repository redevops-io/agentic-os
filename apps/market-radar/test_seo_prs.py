"""Recommendations become one draft pull request per domain on the registered repository, against a fake repository: dry runs push
nothing, a real run pushes only its own branch, the same list never opens a second pull request, and nothing ever merges."""
from __future__ import annotations

import importlib
import subprocess

import pytest

prs = importlib.import_module("market-radar.seo_prs")
loop = importlib.import_module("market-radar.loop")
ENTRY = {"domain": "shop.example.com", "repo": "example-org/shop-web", "base_branch": "main"}
AUDIT = {"site": "https://shop.example.com", "findings": [
    {"id": "SOFT_404:/", "code": "SOFT_404", "page": "/", "severity": "high", "detail": "x", "check": {"kind": "unknown_path_404"}},
    {"id": "BROKEN_LINK:/a/", "code": "BROKEN_LINK", "page": "/a/", "severity": "high", "detail": "y", "check": {"kind": "link_ok", "path": "/a/", "targets": ["/gone/"]}},
]}
GIT = ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]


def recs(audit=AUDIT):
    return loop.recommend({"site_audit": audit})["recommendations"]


def git(*args, cwd):
    return subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    """A fake site repository: a bare repo with one commit on main."""
    work, bare = tmp_path / "work", tmp_path / "origin.git"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    (work / "index.html").write_text("<html></html>")
    git("add", "index.html", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init", cwd=work)
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    return bare


def test_information_alone_opens_nothing():
    assert prs.plan(ENTRY, recs({"site": "https://shop.example.com", "findings": []}), date="2026-12-06") is None


def test_plan_names_the_registered_repo_and_a_digest_branch_and_is_a_draft():
    r = recs()
    p = prs.plan(ENTRY, r, date="2026-12-06", extras={"content_gap_candidates": [
        {"query": "q", "reasons": ["thin"], "best_relevance": 0.7, "model_id": "m", "version": "v"}]})
    assert (p.repo, p.base, p.draft) == ("example-org/shop-web", "main", True)
    assert p.branch == f"market-intelligence/shop.example.com-{r['digest'][:12]}"
    assert p.file_path == f".market-intelligence/recommendations/2026-12-06-{r['digest'][:12]}.md"
    assert "REC-SOFT_404" in p.file_content and '"kind": "unknown_path_404"' in p.file_content
    assert "Content-gap candidates" in p.file_content and "model m, version v" in p.file_content
    assert "draft" in p.body and r["digest"] in p.body


def test_dry_run_prepares_the_branch_locally_and_pushes_nothing(origin, tmp_path):
    p = prs.plan(ENTRY, recs(), date="2026-12-06")
    out = prs.open_draft(p, dry_run=True, clone_from=str(origin), workdir=str(tmp_path / "wd"))
    assert out.outcome == "dry_run", out.detail
    clone = tmp_path / "wd" / "repo"
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == p.branch
    assert (clone / p.file_path).read_text() == p.file_content
    assert git("log", "-1", "--format=%an", cwd=clone) == prs.BOT_NAME
    assert p.branch not in git("branch", "--list", cwd=origin)                     # nothing left the machine
    create = [c for c in out.commands if c[:3] == ["gh", "pr", "create"]][0]
    assert "--draft" in create
    _never_merges(out.commands)


def _never_merges(commands):
    for c in commands:
        words = set(c)
        assert not ({"merge", "--auto", "--admin", "approve"} & words), c
        assert c[:3] != ["gh", "pr", "ready"] and c[:3] != ["gh", "pr", "review"], c
        if c[:1] == ["git"] and "push" in c:
            assert c[-1].startswith("HEAD:refs/heads/market-intelligence/"), c       # only its own branch, never the base


class FakeGh:
    """Runs git for real (against the fake origin) and answers gh itself."""

    def __init__(self, existing=""):
        self.existing, self.calls = existing, []

    def __call__(self, cmd, cwd=None, env=None):
        self.calls.append(list(cmd))
        if cmd[0] == "gh" and cmd[1:3] == ["pr", "list"]:
            assert env and env.get("GH_TOKEN") == "t0k"
            return subprocess.CompletedProcess(cmd, 0, self.existing + "\n", "")
        if cmd[0] == "gh" and cmd[1:3] == ["pr", "create"]:
            return subprocess.CompletedProcess(cmd, 0, "https://github.com/example-org/shop-web/pull/7\n", "")
        return subprocess.run(list(cmd), cwd=cwd, env=env, capture_output=True, text=True)


def test_a_real_run_pushes_its_branch_and_opens_a_draft(origin, tmp_path):
    p = prs.plan(ENTRY, recs(), date="2026-12-06")
    gh = FakeGh()
    out = prs.open_draft(p, dry_run=False, clone_from=str(origin), runner=gh, env={"GH_TOKEN": "t0k"}, workdir=str(tmp_path / "wd"))
    assert out.outcome == "opened" and out.url.endswith("/pull/7"), out.detail
    assert p.branch in git("branch", "--list", cwd=origin)
    assert git("log", "-1", "--format=%s", "main", cwd=origin) == "init"            # the base branch is untouched
    assert "--draft" in [c for c in gh.calls if c[:3] == ["gh", "pr", "create"]][0]
    _never_merges(gh.calls)
    assert "t0k" not in repr(out.to_dict())                                          # the token is never recorded


def test_the_same_list_never_opens_a_second_pull_request(origin, tmp_path):
    p = prs.plan(ENTRY, recs(), date="2026-12-06")
    gh = FakeGh(existing="https://github.com/example-org/shop-web/pull/7")
    out = prs.open_draft(p, dry_run=False, clone_from=str(origin), runner=gh, env={"GH_TOKEN": "t0k"}, workdir=str(tmp_path / "wd"))
    assert out.outcome == "exists" and out.url.endswith("/pull/7")
    assert [c[:3] for c in gh.calls] == [["gh", "pr", "list"]]                      # no clone, no push, no create
    assert p.branch not in git("branch", "--list", cwd=origin)


def test_module_has_no_merge_path():
    src = open(prs.__file__).read()
    assert '"merge"' not in src and "--auto" not in src and '"ready"' not in src and '"review"' not in src
