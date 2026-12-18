"""Every place where the Mac App Store build and the desktop download take different paths is listed in docs/EDITIONS.md.

The owner's rule: only deployment mechanics may differ between the two editions; what a person can do across the apps is
the same in both. This test counts the edition markers in each file and compares the counts with the table in
docs/EDITIONS.md, so a new Store-only (or default-only) branch cannot merge without a row that says what it changes and
why that is mechanics, naming or privacy. A removed branch has to lower or delete its row.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "EDITIONS.md"

# What marks a branch between the editions, per language. The definitions themselves (agentic_os/distribution.py) are not
# counted: everything else that asks "is this the Store build?" is.
PY = re.compile(r"\bis_mac_app_store\(\)|\bbuiltin_endpoint\(|\bstore_identity\(|AGENTIC_OS_DISTRIBUTION")
RS = re.compile(r'feature\s*=\s*"mas"|CARGO_FEATURE_MAS')
JS = re.compile(r"\bisMas\b|\bSTORE_BUILD\b")

SCANS = (
    (("agentic_os", "packaging", "scripts"), "*.py", PY),
    (("deploy/launcher/src-tauri",), "*.rs", RS),
    (("deploy/launcher/ui", "agentic_os"), "*.js", JS),
)
NOT_COUNTED = {"agentic_os/distribution.py"}
KINDS = {"mechanics", "naming", "privacy", "to remove"}

_ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*$")


def _skip(path: Path) -> bool:
    parts = set(path.relative_to(ROOT).parts)
    return bool(parts & {"node_modules", "target", "__pycache__", "dist", "build"})


def counted() -> Counter:
    sites: Counter = Counter()
    for dirs, pattern, marker in SCANS:
        for d in dirs:
            for path in sorted((ROOT / d).rglob(pattern)):
                if _skip(path):
                    continue
                rel = path.relative_to(ROOT).as_posix()
                if rel in NOT_COUNTED:
                    continue
                n = len(marker.findall(path.read_text(encoding="utf-8", errors="replace")))
                if n:
                    sites[rel] += n
    return sites


def table() -> dict:
    text = DOC.read_text(encoding="utf-8")
    begin, end = text.index("<!-- parity-table: begin"), text.index("<!-- parity-table: end -->")
    rows = {}
    for line in text[begin:end].splitlines():
        m = _ROW.match(line)
        if m:
            path, sites, kind, what, why = m.groups()
            assert path not in rows, f"{path} is listed twice in docs/EDITIONS.md"
            rows[path] = (int(sites), kind, what, why)
    return rows


def test_every_branch_between_the_editions_has_a_row():
    found, rows = counted(), table()
    missing = {p: n for p, n in found.items() if p not in rows}
    assert not missing, (
        "These files take a different path in the Mac App Store build but have no row in docs/EDITIONS.md. "
        "Only deployment mechanics may differ between the editions: remove the branch, or add a row saying "
        f"what it changes and why that is mechanics, naming or privacy: {missing}")
    wrong = {p: (n, rows[p][0]) for p, n in found.items() if rows[p][0] != n}
    assert not wrong, (
        "The number of edition branches changed (file: (in the code, in docs/EDITIONS.md)). Update the row and say "
        f"what the new branch changes, or remove it: {wrong}")
    gone = sorted(p for p in rows if p not in found)
    assert not gone, f"docs/EDITIONS.md lists files with no edition branch any more; delete their rows: {gone}"


def test_every_row_says_its_kind_and_reason():
    for path, (_sites, kind, what, why) in table().items():
        kinds = {k.strip() for k in kind.split("/")}
        assert kinds and kinds <= KINDS, f"{path}: kind {kind!r} is not one of {sorted(KINDS)}"
        assert len(what) > 20 and len(why) > 10, f"{path}: say what differs and why it is allowed"
        if "to remove" in kinds:
            assert "workstream" in (what + why).lower(), f"{path}: a branch to remove names who removes it"


def test_the_guard_sees_a_new_branch(tmp_path):
    # The patterns catch the ways the code asks for the edition.
    assert PY.findall("if distribution.is_mac_app_store():\n    x = os.environ['AGENTIC_OS_DISTRIBUTION']") == [
        "is_mac_app_store()", "AGENTIC_OS_DISTRIBUTION"]
    assert len(RS.findall('#[cfg(feature = "mas")]\n#[cfg(not(feature="mas"))]')) == 2
    assert JS.findall("if (isMas) {} if (!STORE_BUILD) {}") == ["isMas", "STORE_BUILD"]
    assert not PY.findall("def is_mac_app_store_like(): pass")


def test_sidekick_knowledge_has_no_edition_branch():
    # One knowledge set for both editions: the module that serves it never asks which build it is.
    assert not PY.findall((ROOT / "agentic_os" / "stack_knowledge.py").read_text(encoding="utf-8"))
