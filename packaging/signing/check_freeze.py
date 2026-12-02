#!/usr/bin/env python3
"""Refuse a prebuild, signing or publication run whose pins do not match the freeze. Standard library only.

    check_freeze.py [--repo DIR] [--require-frozen] [--workflow NAME ...]

The candidate is named in a few places: packaging/signing/freeze.json and, in each workflow below, the BUILD_COMMIT, TREE_PREFIX, PRODUCT_SLUG and PRODUCT_VERSION of its top-level
env. (The confirmation phrases are derived from BUILD_COMMIT at run time and are not written anywhere.) In the repository they are placeholders. At freeze they are set,
together. A guard job runs this with --require-frozen: it refuses when a pin is still a placeholder, when the five workflows and freeze.json do not agree, when the commit is not
in the repository or its tree does not have the tree prefix and the tree in freeze.json. Without --require-frozen it checks only that the pins agree with each other and
that a value that is not a placeholder is well formed (what the unit tests and the pull-request checks run)."""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

PLACEHOLDER = "__SET_AT_FREEZE__"
WORKFLOWS = ("windows-prebuild-r0prime.yml", "windows-prebuild-r0prime-arm64.yml", "windows-signing-r0prime.yml", "windows-signing-r0prime-arm64.yml", "release-publish.yml")
PINS = {"BUILD_COMMIT": "build_commit", "TREE_PREFIX": "tree_prefix", "PRODUCT_SLUG": "product_slug", "PRODUCT_VERSION": "product_version"}
# the one top-level env entry of a workflow: two spaces of indent, upper-case name, a value
LINE = re.compile(r'^ {2,8}(BUILD_COMMIT|TREE_PREFIX|PRODUCT_SLUG|PRODUCT_VERSION): *"?([^"#\n]*?)"? *(?:#.*)?$', re.M)


def pins_of(text: str) -> dict:
    return {m.group(1): m.group(2).strip() for m in LINE.finditer(text)}


def check(repo: Path, require_frozen: bool, names=WORKFLOWS) -> list:
    problems = []
    freeze = json.loads((repo / "packaging" / "signing" / "freeze.json").read_text(encoding="utf-8"))
    for name in names:
        path = repo / ".github" / "workflows" / name
        if not path.is_file():
            problems.append(f"{name}: the workflow does not exist")
            continue
        got = pins_of(path.read_text(encoding="utf-8"))
        for env_name, key in PINS.items():
            if name == "release-publish.yml" and env_name != "BUILD_COMMIT":
                continue
            if env_name not in got:
                problems.append(f"{name}: no {env_name} pin")
            elif got[env_name] != freeze.get(key):
                problems.append(f"{name}: {env_name} is {got[env_name]!r}, freeze.json says {freeze.get(key)!r}")
    placeholders = [k for k in PINS.values() if freeze.get(k) == PLACEHOLDER]
    if require_frozen and (placeholders or freeze.get("tree") == PLACEHOLDER):
        problems.append("the pins are still placeholders (" + ", ".join(placeholders + (["tree"] if freeze.get("tree") == PLACEHOLDER else [])) + "): this candidate is not frozen")
    if not problems or not placeholders:
        commit, tree, prefix = freeze.get("build_commit"), freeze.get("tree"), freeze.get("tree_prefix")
        if commit != PLACEHOLDER and not re.fullmatch(r"[0-9a-f]{40}", str(commit)):
            problems.append("build_commit is not a 40-hex commit")
        if prefix != PLACEHOLDER and not re.fullmatch(r"[0-9a-f]{6,40}", str(prefix)):
            problems.append("tree_prefix is not hex")
        if freeze.get("tree") != PLACEHOLDER and prefix != PLACEHOLDER and not str(freeze.get("tree")).startswith(str(prefix)):
            problems.append("the tree in freeze.json does not start with tree_prefix")
        if commit != PLACEHOLDER and re.fullmatch(r"[0-9a-f]{40}", str(commit)):
            r = subprocess.run(["git", "-C", str(repo), "rev-parse", f"{commit}^{{tree}}"], capture_output=True, text=True)
            if r.returncode != 0:
                if require_frozen:
                    problems.append(f"the build commit {commit[:12]} is not in this repository")
            elif r.stdout.strip() != freeze.get("tree"):
                problems.append(f"the tree of {commit[:12]} is {r.stdout.strip()[:12]}, freeze.json says {str(freeze.get('tree'))[:12]}")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]))
    ap.add_argument("--require-frozen", action="store_true")
    ap.add_argument("--workflow", action="append")
    a = ap.parse_args(argv)
    problems = check(Path(a.repo), a.require_frozen, tuple(a.workflow) if a.workflow else WORKFLOWS)
    for p in problems:
        print("FREEZE REFUSED: " + p, file=sys.stderr)
    if not problems:
        print("freeze pins agree" + (" and are set" if a.require_frozen else ""))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
