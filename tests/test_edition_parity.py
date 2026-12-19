"""Every place where the Mac App Store build and the desktop download take different paths is listed in docs/EDITIONS.md.

The owner's rule: only deployment mechanics may differ between the two editions; what a person can do across the apps is
the same in both. This test counts the edition markers in each file and compares the counts with the table in
docs/EDITIONS.md, so a new Store-only (or default-only) branch cannot merge without a row that says what it changes and
why that is mechanics, naming or privacy. A removed branch has to lower or delete its row.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "EDITIONS.md"

# What marks a branch between the editions. The definitions themselves (agentic_os/distribution.py) are not counted: everything else that
# asks "is this the Store build?" is.
#
# Python is read as a syntax tree, so comments and docstrings never count, and a value DERIVED from a marker counts at every use:
#   * a call of is_mac_app_store / builtin_endpoint / store_identity, however it is reached (distribution.is_mac_app_store(), an `as` alias);
#   * the names DISTRIBUTION_ENV, MAC_APP_STORE, APP_SANDBOX_CONTAINER_ID (imported, aliased or as an attribute) and the exact strings
#     "AGENTIC_OS_DISTRIBUTION" and "APP_SANDBOX_CONTAINER_ID";
#   * every later read of a name bound to the edition question itself (store_build = is_mac_app_store(), or a comparison, `not`,
#     `and` / `or` built on a marker): each `if store_build:` is one more use. Values such as builtin_endpoint(url) are data and their
#     uses are not followed.
# Rust and JavaScript are matched by pattern after their comments are removed.
MARKER_FUNCS = {"is_mac_app_store", "builtin_endpoint", "store_identity"}
MARKER_NAMES = {"DISTRIBUTION_ENV", "MAC_APP_STORE", "APP_SANDBOX_CONTAINER_ID"}
MARKER_STRINGS = {"AGENTIC_OS_DISTRIBUTION", "APP_SANDBOX_CONTAINER_ID"}
RS = re.compile(r'feature\s*=\s*"mas"|CARGO_FEATURE_MAS')
JS = re.compile(r"\bisMas\b|\bSTORE_BUILD\b")
_RS_COMMENT = re.compile(r"(?<!:)//[^\n]*|/\*.*?\*/", re.S)
_JS_COMMENT = re.compile(r"(?<![:\\])//[^\n]*|/\*.*?\*/|<!--.*?-->", re.S)

SCANS = (
    (("agentic_os", "packaging", "scripts"), ("*.py",), "py"),
    (("deploy/launcher/src-tauri",), ("*.rs",), "rs"),
    (("deploy/launcher/ui", "agentic_os"), ("*.js", "*.mjs", "*.ts", "*.html"), "js"),
)
NOT_COUNTED = {"agentic_os/distribution.py"}
KINDS = {"mechanics", "naming", "privacy", "to remove"}

_ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*$")


def _skip(path: Path) -> bool:
    parts = set(path.relative_to(ROOT).parts)
    return bool(parts & {"node_modules", "target", "__pycache__", "dist", "build"})


def python_uses(source: str) -> int:
    """The number of edition-marker uses in a Python module (see the comment above)."""
    tree = ast.parse(source)
    funcs, names = set(MARKER_FUNCS), set(MARKER_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name in MARKER_FUNCS:
                    funcs.add(a.asname or a.name)
                elif a.name in MARKER_NAMES:
                    names.add(a.asname or a.name)

    def is_marker(n: ast.AST, derived: set) -> bool:
        if isinstance(n, ast.Call):
            f = n.func
            return (isinstance(f, ast.Name) and f.id in funcs) or (isinstance(f, ast.Attribute) and f.attr in MARKER_FUNCS)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            return n.id in names or n.id in derived
        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load):
            return n.attr in MARKER_NAMES
        return isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in MARKER_STRINGS

    def is_test(n: ast.AST, derived: set) -> bool:
        """An expression that IS the edition question: a Store check or the Store identity, a derived name, or not / and / or /
        a comparison built on one. (A value such as builtin_endpoint(url) is data, not a question: its uses are not followed.)"""
        if isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            return name in (funcs - {"builtin_endpoint"}) or (isinstance(f, ast.Attribute) and f.attr in {"is_mac_app_store", "store_identity"})
        if isinstance(n, ast.Name):
            return n.id in derived
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            return is_test(n.operand, derived)
        if isinstance(n, ast.BoolOp):
            return any(is_test(v, derived) for v in n.values)
        if isinstance(n, ast.Compare):
            return any(is_marker(x, derived) for x in ast.walk(n))
        return False

    derived: set = set()
    while True:                                    # names bound to the edition question, followed until nothing new is bound
        new = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None and is_test(node.value, derived):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                new |= {tg.id for tg in targets if isinstance(tg, ast.Name) and tg.id not in derived}
        if not new:
            break
        derived |= new
    return sum(1 for n in ast.walk(tree) if is_marker(n, derived))


def uses(kind: str, source: str) -> int:
    if kind == "py":
        return python_uses(source)
    if kind == "rs":
        return len(RS.findall(_RS_COMMENT.sub("", source)))
    return len(JS.findall(_JS_COMMENT.sub("", source)))


def counted() -> Counter:
    sites: Counter = Counter()
    for dirs, patterns, kind in SCANS:
        for d in dirs:
            for pattern in patterns:
                for path in sorted((ROOT / d).rglob(pattern)):
                    if _skip(path):
                        continue
                    rel = path.relative_to(ROOT).as_posix()
                    if rel in NOT_COUNTED:
                        continue
                    n = uses(kind, path.read_text(encoding="utf-8", errors="replace"))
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
            assert re.search(r"#\d{3,}", what + why), f"{path}: a branch to remove names the pull request that removes it (#NNNN)"


def test_the_guard_sees_a_new_branch():
    # every form of asking for the edition counts; comments, docstrings and look-alikes do not
    assert python_uses("if distribution.is_mac_app_store():\n    x = os.environ['AGENTIC_OS_DISTRIBUTION']") == 2
    assert python_uses('"""AGENTIC_OS_DISTRIBUTION is_mac_app_store()"""\n# is_mac_app_store()\ndef is_mac_app_store_like(): pass') == 0
    assert python_uses("from .distribution import is_mac_app_store as mas\nif mas(): pass") == 1
    assert python_uses("from .distribution import DISTRIBUTION_ENV, MAC_APP_STORE\nok = os.environ.get(DISTRIBUTION_ENV) == MAC_APP_STORE") == 2
    assert python_uses("box = os.environ.get('APP_SANDBOX_CONTAINER_ID')") == 1
    # a value derived from a marker counts at every use: one more branch on the same variable is one more use
    one = "store_build = is_mac_app_store()\nif store_build: a()\nif not store_build: b()\n"
    assert python_uses(one) == 3
    assert python_uses(one + "x = 1 if store_build else 2\n") == 4
    assert python_uses("s = is_mac_app_store()\nt = s and y\nif t: pass") == 3          # the call, s, and t: followed through a second name
    # Rust and JavaScript: comments do not count
    assert uses("rs", '#[cfg(feature = "mas")]\n// feature = "mas"\n/* feature = "mas" */\n#[cfg(not(feature="mas"))]') == 2
    assert uses("js", "if (isMas) {} // isMas\n/* STORE_BUILD */ if (!STORE_BUILD) {}") == 2
    assert uses("js", "const u = 'http://x/'; if (STORE_BUILD) {}") == 1                   # a URL's // is not a comment


def test_a_swap_of_a_comment_for_a_branch_changes_the_count():
    # replacing a mention in a comment by a real branch raises the count (comments never count)
    before = "# uses is_mac_app_store() somewhere\nstore = is_mac_app_store()\nif store: a()\n"
    after = "store = is_mac_app_store()\nif store: a()\nif store: b()\n"
    assert python_uses(after) == python_uses(before) + 1


def test_sidekick_knowledge_has_no_edition_branch():
    # One knowledge set for both editions: the module that serves it never asks which build it is.
    assert python_uses((ROOT / "agentic_os" / "stack_knowledge.py").read_text(encoding="utf-8")) == 0
