"""Repository-host metadata (CODEOWNERS, .github, ...) does not reach an image.

A Dockerfile that copies the whole build context (`COPY . /app`) would, without an exclusion, put `.github/CODEOWNERS` -- which names
reviewers -- in an image layer, and the publication privacy gate (scripts/release/image_gate.py) refuses such an image. No Dockerfile in the
tree copies the whole context today (the published images copy named paths); these checks keep the exclusion in place anyway, keep every
Dockerfile from naming such a path as a COPY source, and hold what the images do copy to the same rule. They use a small matcher in the same
style as tests/test_root_dockerfile.py; the real Docker matching was also checked (build context before and after) when the exclusion was added.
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


WHOLE_CONTEXT = {".", "./", "*", "./*", "/"}


def dockerfiles():
    for f in sorted(ROOT.rglob("*")):
        if f.is_file() and not SKIP & set(f.relative_to(ROOT).parts) and re.fullmatch(r"(?i)dockerfile.*", f.name) and f.suffix not in (".py", ".md"):
            yield f


def context_sources(dockerfile_text: str) -> list[str]:
    """Every COPY/ADD source taken from the build context (`--from=` copies come from a stage or an image, not from the context)."""
    out: list[str] = []
    for line in re.sub(r"\\\r?\n", " ", dockerfile_text).splitlines():
        m = re.match(r"\s*(?:COPY|ADD)\s+((?:--\S+\s+)*)(.+)", line, re.I)
        if m and "--from=" not in m.group(1):
            words = m.group(2).strip()
            parts = re.findall(r'"([^"]*)"', words) if words.startswith("[") else words.split()
            out += parts[:-1]
    return out


def test_the_whole_context_detector_sees_every_form_of_a_whole_context_copy():
    for line in ("COPY . /app", "COPY . .", "ADD ./ /app", "COPY --chown=1:1 . /app", "copy * /app/", 'COPY [".", "/app"]', "COPY \\\n  . /app"):
        assert WHOLE_CONTEXT & set(context_sources(line)), line
    for line in ("COPY pyproject.toml ./", "COPY agentic_os ./agentic_os", "COPY --from=build . /app", "# COPY . /app"):
        assert not WHOLE_CONTEXT & set(context_sources(line)), line


def test_a_whole_context_copy_is_only_acceptable_while_the_exclusion_exists():
    pats = patterns((ROOT / ".dockerignore").read_text())
    found = list(dockerfiles())
    assert {"Dockerfile", "Dockerfile.projects"} <= {f.relative_to(ROOT).as_posix() for f in found}
    whole = [f.relative_to(ROOT).as_posix() for f in found if WHOLE_CONTEXT & set(context_sources(f.read_text(errors="replace")))]
    for rel in (".github/CODEOWNERS", ".github/workflows/tests.yml", "CODEOWNERS", ".mailmap", "AUTHORS"):
        assert ignored(rel, pats), f"{rel} must stay out of every build context (whole-context copies now: {whole})"


def test_what_the_published_images_copy_carries_no_repository_metadata():
    """The two images that are published from the repository root copy named paths: expand them and hold every file to the rule."""
    pats = patterns((ROOT / ".dockerignore").read_text())
    for name in ("Dockerfile", "Dockerfile.projects"):
        sources = context_sources((ROOT / name).read_text())
        assert "pyproject.toml" in sources, f"{name}: the COPY sources were not read"
        copied: list[str] = []
        for src in sources:
            base = ROOT / src
            if base.is_dir():
                copied += [p.relative_to(ROOT).as_posix() for p in base.rglob("*") if p.is_file() and not SKIP & set(p.relative_to(ROOT).parts)]
            else:
                copied.append(base.relative_to(ROOT).as_posix())
        leaking = [rel for rel in copied if (METADATA_NAME.match(Path(rel).name) or rel.startswith(".github/")) and not ignored(rel, pats)]
        assert not leaking, f"{name} would copy repository metadata into the image: {leaking}"
