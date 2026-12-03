"""Repository-host metadata (CODEOWNERS, .github, ...) does not reach an image.

`Dockerfile.projects` copies the whole build context (`COPY . /app`). Without an exclusion, `.github/CODEOWNERS` -- which names reviewers --
lands in an image layer, and the publication privacy gate (scripts/release/image_gate.py) refuses that image. These checks keep the
exclusion in place and keep every Dockerfile from naming such a path as a COPY source. They use a small matcher in the same style as
tests/test_root_dockerfile.py; the real Docker matching was also checked (build context before and after) when the exclusion was added.
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
METADATA_NAME = re.compile(r"^(CODEOWNERS.*|\.mailmap|AUTHORS|CONTRIBUTORS|MAINTAINERS)$")
SKIP = {".git", "node_modules", "__pycache__", ".venv"}


def patterns(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]


def ignored(rel: str, pats: list[str]) -> bool:
    """A small .dockerignore matcher: `**/x` matches at any depth, anything else matches the path or a parent directory from the root."""
    parts = rel.strip("/").split("/")
    for pat in pats:
        if pat.startswith("!"):
            continue
        pat = pat.rstrip("/")
        if pat.startswith("**/"):
            tail = pat[3:]
            if any(fnmatch.fnmatchcase("/".join(parts[i:j]), tail) for i in range(len(parts)) for j in range(i + 1, len(parts) + 1)):
                return True
        elif any(fnmatch.fnmatchcase("/".join(parts[:i]), pat) for i in range(1, len(parts) + 1)):
            return True
    return False


def tree_files():
    for p in sorted(ROOT.rglob("*")):
        if p.is_file() and not (SKIP & set(p.relative_to(ROOT).parts)):
            yield p.relative_to(ROOT).as_posix()


def test_the_matcher_matches_what_docker_matches_for_these_patterns():
    pats = patterns((ROOT / ".dockerignore").read_text())
    for rel in (".github/CODEOWNERS", ".github/workflows/ci.yml", "docs/legal/CODEOWNERS", "a/b/CODEOWNERS.proposed", ".mailmap", "AUTHORS", "x/MAINTAINERS", "x/CONTRIBUTORS"):
        assert ignored(rel, pats), rel
    for rel in ("agentic_os/authors.py", "README.md", "docs/github/notes.md", "agentic_os/maintainers_view.py", "deploy/assets/x.json", "pyproject.toml", ".gitignore"):
        assert not ignored(rel, pats), rel
    assert ignored(".github/CODEOWNERS", [p for p in pats if p != ".github"])                  # two independent patterns cover it
    assert not ignored(".github/CODEOWNERS", [p for p in pats if p not in (".github", "**/CODEOWNERS*")])    # without them the file is in the context
    assert not ignored(".github/workflows/ci.yml", [p for p in pats if p != ".github"])


def test_every_metadata_file_in_the_tree_is_excluded_from_the_build_context():
    pats = patterns((ROOT / ".dockerignore").read_text())
    found = [rel for rel in tree_files() if METADATA_NAME.match(Path(rel).name) or rel.startswith(".github/")]
    assert ".github/CODEOWNERS" in found, "the file this guard exists for is gone: update the guard, do not delete it silently"
    leaking = [rel for rel in found if not ignored(rel, pats)]
    assert not leaking, f"repository metadata would be copied into an image by `COPY . /app`: {leaking}"


def test_no_dockerfile_copies_repository_metadata_by_name():
    for f in sorted(ROOT.rglob("*")):
        if not f.is_file() or SKIP & set(f.relative_to(ROOT).parts) or not re.fullmatch(r"(?i)dockerfile.*", f.name) or f.suffix in (".py", ".md"):
            continue
        for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
            m = re.match(r"\s*(?:COPY|ADD)\s+(?:--\S+\s+)*(.+)", line, re.I)
            if m and not line.lstrip().startswith("#"):
                sources = m.group(1).split()[:-1]
                assert not any(s.startswith(".github") or "CODEOWNERS" in s or s == ".mailmap" for s in sources), f"{f.relative_to(ROOT)}:{n}: {line.strip()}"


def test_a_whole_context_copy_is_only_acceptable_while_the_exclusion_exists():
    pats = patterns((ROOT / ".dockerignore").read_text())
    whole = [f.relative_to(ROOT).as_posix() for f in sorted(ROOT.glob("Dockerfile*"))
             if re.search(r"(?mi)^\s*(?:COPY|ADD)\s+(?:--\S+\s+)*\.\s+\S+", f.read_text())]
    assert whole, "Dockerfile.projects no longer copies the whole context: the exclusion may be simplified, then this check removed"
    assert ignored(".github/CODEOWNERS", pats), f"{whole} copy the whole context, so .github must be excluded"
