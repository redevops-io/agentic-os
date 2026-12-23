#!/usr/bin/env python3
"""Refuse a prebuild, signing or publication run whose pins do not match the freeze. Standard library only.

    check_freeze.py [--repo DIR] [--require-frozen] [--group G ...] [--workflow NAME ...]
    check_freeze.py [--repo DIR] --print-group G          prints "<commit> <tree>" of a frozen group (what release-publish reads)

Each platform group (packaging/acceptance/required_gates.json platform_groups: macos-dmg, windows, linux-deb, linux-appimage) is frozen on its own: packaging/signing/freeze.json
names the commit and tree of each group, so a group that is not rebuilt keeps its pin while another group is corrected and frozen again. The Windows workflows below pin the
WINDOWS group only: BUILD_COMMIT and TREE_PREFIX of their top-level env are the windows group's commit and tree prefix, PRODUCT_SLUG and PRODUCT_VERSION the release's. (The
confirmation phrases are derived from BUILD_COMMIT at run time and are not written anywhere.) release-publish.yml names no commit: it reads each published group's pin here.
In the repository the pins may be placeholders. A guard job runs this with --require-frozen and the groups it serves: it refuses when one of their pins is still a placeholder,
when the workflows and freeze.json do not agree, when a commit is not in the repository or its tree is not the frozen one. Only the named groups' pins are read: a run for
the Linux groups does not read the Windows workflows, so a Windows re-freeze in progress does not hold it back. Without --group every group is checked. The arm64 Store-track
workflows build the same Windows correction as the x64 ones and carry the same windows pin (one Windows freeze, one commit for both architectures).
Without --require-frozen it checks only that the pins agree with each other and that a value that is not a placeholder is well formed (what the unit tests and the pull-request
checks run). A freeze.json of the earlier shape (one build_commit, tree, tree_prefix for everything) is read as every group at that commit."""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

PLACEHOLDER = "__SET_AT_FREEZE__"
WORKFLOWS = ("windows-prebuild-r0prime.yml", "windows-prebuild-r0prime-arm64.yml", "windows-signing-r0prime.yml", "windows-signing-r0prime-arm64.yml", "release-publish.yml")
#: the group whose pins the Windows workflows carry
WINDOWS_GROUP = "windows"
# the one top-level env entry of a workflow: two spaces of indent, upper-case name, a value
LINE = re.compile(r'^ {2,8}(BUILD_COMMIT|TREE_PREFIX|PRODUCT_SLUG|PRODUCT_VERSION): *"?([^"#\n]*?)"? *(?:#.*)?$', re.M)


def pins_of(text: str) -> dict:
    return {m.group(1): m.group(2).strip() for m in LINE.finditer(text)}


def known_groups(repo: Path) -> list:
    spec = json.loads((repo / "packaging" / "acceptance" / "required_gates.json").read_text(encoding="utf-8")).get("platform_groups") or {}
    return sorted(spec.get("groups") or {})


def group_pins(freeze: dict, groups: list) -> dict:
    """{group: {"commit", "tree", "tree_prefix"}}; the earlier one-commit shape is every group at that commit."""
    if "groups" in freeze:
        return {g: dict(v) for g, v in (freeze.get("groups") or {}).items()}
    one = {"commit": freeze.get("build_commit", PLACEHOLDER), "tree": freeze.get("tree", PLACEHOLDER), "tree_prefix": freeze.get("tree_prefix", PLACEHOLDER)}
    return {g: dict(one) for g in groups}


def check(repo: Path, require_frozen: bool, names=WORKFLOWS, require_groups=None) -> list:
    problems = []
    freeze = json.loads((repo / "packaging" / "signing" / "freeze.json").read_text(encoding="utf-8"))
    groups = known_groups(repo)
    pins = group_pins(freeze, groups)
    if sorted(pins) != groups:
        problems.append(f"freeze.json pins the groups {sorted(pins)}; the platform groups are {groups}")
    required = list(require_groups) if require_groups else groups
    win = pins.get(WINDOWS_GROUP) or {}
    want = {"BUILD_COMMIT": win.get("commit"), "TREE_PREFIX": win.get("tree_prefix"), "PRODUCT_SLUG": freeze.get("product_slug"), "PRODUCT_VERSION": freeze.get("product_version")}
    for name in names:
        if name != "release-publish.yml" and WINDOWS_GROUP not in required:
            continue                                    # a run that serves other groups only: a Windows re-freeze in progress does not hold it back
        path = repo / ".github" / "workflows" / name
        if not path.is_file():
            problems.append(f"{name}: the workflow does not exist")
            continue
        text = path.read_text(encoding="utf-8")
        if name == "release-publish.yml":
            if pins_of(text):
                problems.append("release-publish.yml: a pin in its env (one BUILD_COMMIT for every group) couples the groups again; it reads each group's pin from freeze.json")
            continue
        got = pins_of(text)
        for env_name, value in want.items():
            if env_name not in got:
                problems.append(f"{name}: no {env_name} pin")
            elif got[env_name] != value:
                problems.append(f"{name}: {env_name} is {got[env_name]!r}, freeze.json ({WINDOWS_GROUP} group) says {value!r}")
    unknown = [g for g in required if g not in groups]
    if unknown:
        problems.append(f"no such platform group: {unknown}")
    if require_frozen:
        open_ = [k for k in ("product_slug", "product_version") if freeze.get(k) in (None, PLACEHOLDER)]
        open_ += [f"{g}.{k}" for g in required if g in pins for k in ("commit", "tree") + (("tree_prefix",) if g == WINDOWS_GROUP else ()) if pins[g].get(k) in (None, PLACEHOLDER)]
        open_ += [f"{g} (not pinned)" for g in required if g in groups and g not in pins]
        if open_:
            problems.append("the pins are still placeholders (" + ", ".join(open_) + "): this candidate is not frozen")
    for g, p in sorted(pins.items()):
        if g not in required:
            continue                                    # only the pins of the groups this run serves (all of them without --group)
        commit, tree, prefix = p.get("commit"), p.get("tree"), p.get("tree_prefix")
        if commit != PLACEHOLDER and not re.fullmatch(r"[0-9a-f]{40}", str(commit)):
            problems.append(f"{g}: commit is not a 40-hex commit")
        if tree != PLACEHOLDER and not re.fullmatch(r"[0-9a-f]{40}", str(tree)):
            problems.append(f"{g}: tree is not a 40-hex tree")
        if prefix not in (None, PLACEHOLDER) and not re.fullmatch(r"[0-9a-f]{6,40}", str(prefix)):
            problems.append(f"{g}: tree_prefix is not hex")
        if prefix not in (None, PLACEHOLDER) and tree != PLACEHOLDER and not str(tree).startswith(str(prefix)):
            problems.append(f"{g}: the tree in freeze.json does not start with tree_prefix")
        if commit != PLACEHOLDER and re.fullmatch(r"[0-9a-f]{40}", str(commit)):
            r = subprocess.run(["git", "-C", str(repo), "rev-parse", f"{commit}^{{tree}}"], capture_output=True, text=True)
            if r.returncode != 0:
                if require_frozen:
                    problems.append(f"{g}: the build commit {commit[:12]} is not in this repository")
            elif r.stdout.strip() != tree:
                problems.append(f"{g}: the tree of {commit[:12]} is {r.stdout.strip()[:12]}, freeze.json says {str(tree)[:12]}")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]))
    ap.add_argument("--require-frozen", action="store_true")
    ap.add_argument("--group", action="append", help="with --require-frozen: the groups this run serves (default: every group)")
    ap.add_argument("--workflow", action="append")
    ap.add_argument("--print-group", help="print '<commit> <tree>' of this group after the check (refused unless it is frozen)")
    a = ap.parse_args(argv)
    groups = list(a.group or []) + ([a.print_group] if a.print_group else [])
    problems = check(Path(a.repo), a.require_frozen or bool(a.print_group), tuple(a.workflow) if a.workflow else WORKFLOWS, groups or None)
    for p in problems:
        print("FREEZE REFUSED: " + p, file=sys.stderr)
    if problems:
        return 1
    if a.print_group:
        freeze = json.loads((Path(a.repo) / "packaging" / "signing" / "freeze.json").read_text(encoding="utf-8"))
        p = group_pins(freeze, known_groups(Path(a.repo)))[a.print_group]
        print(p["commit"], p["tree"])
        return 0
    print("freeze pins agree" + (" and are set" if a.require_frozen else "") + (f" ({', '.join(groups)})" if groups else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
