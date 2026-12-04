"""The version a consumer reads must be the version that was released.

Three releases across this runtime family shipped with `__version__` disagreeing
with the packaging metadata — `runtime-contracts` v0.2.0, and `agentic-os`
v0.2.0 and v0.2.1. Every one was invisible from inside the repository that
released it, because nothing here reads its own version or builds its own
package, and obvious in the first command of the consumer that installed it.

A version string that lies is worse than no version string, because a version
string is checked. This makes the check local, where the fix is.
"""
from __future__ import annotations

import re
from pathlib import Path

import agentic_os

ROOT = Path(__file__).resolve().parent.parent


def declared() -> str:
    return re.search(r'^version = "([^"]+)"',
                     (ROOT / "pyproject.toml").read_text(), re.M).group(1)


def test_the_module_version_matches_the_package_version():
    assert agentic_os.__version__ == declared()


def test_the_locks_name_the_same_version_of_this_package():
    for lock in ("uv.lock", "integrations/voice-pipecat/uv.lock"):
        found = re.findall(r'^name = "agentic-os"\nversion = "([^"]+)"', (ROOT / lock).read_text(), re.M)
        assert found == [declared()], lock


def test_the_tree_is_newer_than_every_published_kernel_release():
    """pip leaves an installed package alone when the version it is asked to install is the one it has: a tree that still carries a
    published version number upgrades the dependencies and keeps the old code. While CHANGELOG.md has an ``## Unreleased`` section the
    version must be above every published one; a release commit renames that section, and then equals the newest heading."""
    changelog = (ROOT / "CHANGELOG.md").read_text()
    published = max(tuple(map(int, v)) for v in re.findall(r"^## v(\d+)\.(\d+)\.(\d+)\b", changelog, re.M))
    mine = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(\.dev\d+|rc\d+)?", declared())      # standard library only: this file is in the native core
    assert mine, f"{declared()} is none of X.Y.Z, X.Y.ZrcN and X.Y.Z.devN"
    base = tuple(map(int, mine.groups()[:3]))
    if mine.group(4) or re.search(r"^## Unreleased", changelog, re.M):
        assert base > published, f"{declared()} is not newer than the published {published}"
    else:
        assert base >= published, f"{declared()} is older than the published {published}"


def test_direct_references_are_permitted_by_the_build_backend():
    """v0.2.0 built here and installed nowhere. `runtime-contracts` is pinned by
    git tag, which hatchling calls a direct reference and refuses unless this is
    set — and the tests never noticed, because they run from the source tree."""
    text = (ROOT / "pyproject.toml").read_text()
    if "git+" in text:
        assert re.search(r"^allow-direct-references\s*=\s*true", text, re.M), (
            "a git-pinned dependency without "
            "`[tool.hatch.metadata] allow-direct-references = true` makes every "
            "tag unusable by any consumer")
