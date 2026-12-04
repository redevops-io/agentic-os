#!/usr/bin/env python3
"""Guards of .github/workflows/oci-maintenance-release.yml. This file is TRUSTED code (it runs from `main`); it is applied to the tree of a release tag
that is NOT trusted (a patch tag derived from an already published release). It decides whether that tag may be published as a maintenance release.

  maintenance_release_checks.py scope --src DIR --base vX.Y.Z --ref vX.Y.Z
      the ref commit descends from the base commit, and what changed is ONLY the base-image pin and the dependency constraints wiring (see ALLOWED_PATHS and
      dockerfile_problems): no application file, no workflow, no other build input.
  maintenance_release_checks.py equivalence --image IMG --base-image IMG
      the installed Python packages and every file of the installed agentic_os package are identical in the two images (linux/amd64).
  maintenance_release_checks.py versions --image IMG
      prints the versions of zlib1g and libzstd1 in the image (evidence for the residual-vulnerability record; not a gate).

Exit 0 = every guard passed; 1 = a guard refused (each reason is printed); 2 = bad usage."""
from __future__ import annotations

import argparse
import collections
import fnmatch
import re
import subprocess
import sys
from typing import Iterable, List, Sequence

TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
#: the ONLY paths a maintenance release may change. Not the application, not the workflows, not the packaging, not the lockfiles.
ALLOWED_PATHS = ("Dockerfile", "Dockerfile.projects", "packaging/oci-constraints/*", "scripts/release/oci_prepare.sh")
DOCKERFILES = ("Dockerfile", "Dockerfile.projects")
CONSTRAINTS_FLAG = " -c constraints.txt"
COPY_CONSTRAINTS = re.compile(r"^COPY packaging/oci-constraints/[A-Za-z0-9._-]+\.txt \./constraints\.txt$")
FROM = re.compile(r"^FROM\s+(\S+)(\s+.*)?$")
SITE = "/usr/local/lib/python3.12/site-packages"


def _git(src: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", src, *args], capture_output=True, text=True, check=check)


def _commit(src: str, tag: str) -> str:
    return _git(src, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}").stdout.strip()


def dockerfile_problems(path: str, old: str, new: str) -> List[str]:
    """A Dockerfile may change in exactly three ways: the base image's digest pin (and comments), the COPY of one constraints file, and `-c constraints.txt`
    added to a pip install line. Every other added or removed line is a refusal."""
    problems: List[str] = []
    old_l, new_l = old.splitlines(), new.splitlines()
    removed = collections.Counter(old_l) - collections.Counter(new_l)
    added = collections.Counter(new_l) - collections.Counter(old_l)
    old_from = [m.group(1).split("@")[0] for l in old_l if (m := FROM.match(l))]
    for line in new_l:
        m = FROM.match(line)
        if m and "@sha256:" not in m.group(1):
            problems.append(f"{path}: FROM is not pinned by digest: {line.strip()}")
    for line in added:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = FROM.match(line)
        if m:
            if "@sha256:" in m.group(1) and m.group(1).split("@")[0] in old_from:
                continue
            problems.append(f"{path}: a FROM line other than a re-pin of the existing base image: {s}")
            continue
        if COPY_CONSTRAINTS.match(line):
            continue
        if CONSTRAINTS_FLAG in line and (line.replace(CONSTRAINTS_FLAG, "", 1) in removed) and "pip install" in line:
            continue
        problems.append(f"{path}: an added line outside the allowed changes: {s[:120]}")
    for line in removed:
        s = line.strip()
        if not s or s.startswith("#") or FROM.match(line):
            continue
        if any(a.replace(CONSTRAINTS_FLAG, "", 1) == line for a in added if CONSTRAINTS_FLAG in a):
            continue
        problems.append(f"{path}: a removed line outside the allowed changes: {s[:120]}")
    return problems


def scope_problems(src: str, base: str, ref: str) -> List[str]:
    problems: List[str] = []
    for name, tag in (("base_tag", base), ("ref", ref)):
        if not TAG.match(tag):
            problems.append(f"{name} must look like v1.2.3, got {tag!r}")
    if problems:
        return problems
    if base == ref:
        return ["ref and base_tag are the same tag"]
    try:
        bc, rc = _commit(src, base), _commit(src, ref)
    except subprocess.CalledProcessError as e:
        return [f"a tag does not exist in this checkout: {(e.stderr or '').strip()[:160]}"]
    if bc == rc:
        return ["ref points at the same commit as base_tag: nothing to release"]
    if _git(src, "merge-base", "--is-ancestor", bc, rc, check=False).returncode != 0:
        return [f"{ref} ({rc[:12]}) is not a descendant of {base} ({bc[:12]}): a maintenance release is a patch of a published release"]
    raw = _git(src, "diff", "--raw", "--no-renames", "-z", f"{bc}", f"{rc}").stdout
    parts = raw.split("\0")
    i = 0
    changed: List[str] = []
    while i + 1 < len(parts) and parts[i].startswith(":"):
        meta, path = parts[i].split(), parts[i + 1]
        i += 2
        old_mode, new_mode, status = meta[0].lstrip(":"), meta[1], meta[4][0]
        changed.append(path)
        if not any(fnmatch.fnmatchcase(path, pat) for pat in ALLOWED_PATHS):
            problems.append(f"{path}: not an allowed path for a maintenance release (allowed: {', '.join(ALLOWED_PATHS)})")
            continue
        if status not in ("A", "M") or new_mode not in ("100644", "100755"):
            problems.append(f"{path}: only added or modified regular files are allowed (status {status}, mode {new_mode})")
            continue
        if path in DOCKERFILES:
            old = _git(src, "show", f"{bc}:{path}").stdout
            new = _git(src, "show", f"{rc}:{path}").stdout
            problems += dockerfile_problems(path, old, new)
    if not changed:
        problems.append("the two tags have identical trees")
    return problems


def compare_sets(label: str, a: Iterable[str], b: Iterable[str]) -> List[str]:
    sa, sb = set(a), set(b)
    out = [f"{label}: only in the new image: {x}" for x in sorted(sa - sb)]
    out += [f"{label}: only in the base image: {x}" for x in sorted(sb - sa)]
    return out


def _docker(image: str, *cmd: str) -> List[str]:
    p = subprocess.run(["docker", "run", "--rm", "--platform", "linux/amd64", "--entrypoint", cmd[0], image, *cmd[1:]], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"docker run {image} {' '.join(cmd)[:60]} failed: {p.stderr.strip()[:200]}")
    return [l for l in p.stdout.splitlines() if l.strip()]


def image_facts(image: str) -> dict:
    freeze = _docker(image, "python", "-m", "pip", "freeze")
    files = _docker(image, "sh", "-c", f"cd {SITE} && find agentic_os agentic_os-*.dist-info -type f | sort | xargs sha256sum")
    return {"freeze": freeze, "files": files}


def equivalence_problems(image: str, base_image: str) -> List[str]:
    a, b = image_facts(image), image_facts(base_image)
    problems = compare_sets("python packages", a["freeze"], b["freeze"]) + compare_sets("agentic_os files", a["files"], b["files"])
    if not a["files"]:
        problems.append("no agentic_os files were found in the new image: the comparison would prove nothing")
    return problems


def main(argv: Sequence[str] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scope"); s.add_argument("--src", required=True); s.add_argument("--base", required=True); s.add_argument("--ref", required=True)
    e = sub.add_parser("equivalence"); e.add_argument("--image", required=True); e.add_argument("--base-image", required=True)
    v = sub.add_parser("versions"); v.add_argument("--image", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "scope":
        problems = scope_problems(a.src, a.base, a.ref)
        what = f"scope: {a.ref} is a patch of {a.base} that changes only the allowed paths and lines"
    elif a.cmd == "equivalence":
        problems = equivalence_problems(a.image, a.base_image)
        what = "equivalence: the new image has the same Python packages and the same agentic_os files as the base release image"
    else:
        for l in _docker(a.image, "dpkg-query", "-W", "-f", "${Package} ${Version}\n", "zlib1g", "libzstd1"):
            print(l)
        return 0
    for p in problems:
        print("REFUSED: " + p)
    if not problems:
        print("PASS " + what)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
