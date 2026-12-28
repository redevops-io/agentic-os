#!/usr/bin/env python3
"""The signing venv holds exactly the packages of its hash lock, at the locked versions, and nothing else (pip, setuptools and wheel, which the venv itself brings, aside).

    <venv python> -I check_venv_matches_lock.py signing-venv.lock

The lock is installed with `pip install --require-hashes --only-binary=:all: --no-deps`; this is the check after that, so that what the scope file hashes ('tool_python_packages_sha256')
is a known set, not whatever a dependency resolver chose on the day."""
import importlib.metadata as metadata
import re
import sys

VENV_OWN = {"pip", "setuptools", "wheel"}


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked(path: str) -> dict:
    out = {}
    for line in open(path, encoding="utf-8"):
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\;]+)", line)
        if m:
            out[norm(m.group(1))] = m.group(2)
    return out


def problems(path: str) -> list:
    want = locked(path)
    have = {norm(d.metadata["Name"]): d.version for d in metadata.distributions() if norm(d.metadata["Name"]) not in VENV_OWN}
    out = [f"{n}: locked {v}, installed {have.get(n)}" for n, v in sorted(want.items()) if have.get(n) != v]
    out += [f"{n} {v} is installed and is not in the lock" for n, v in sorted(have.items()) if n not in want]
    if not want:
        out.append("the lock names no package")
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: check_venv_matches_lock.py LOCK", file=sys.stderr)
        return 2
    bad = problems(argv[0])
    for p in bad:
        print("VENV: " + p, file=sys.stderr)
    print("the venv holds exactly the locked packages" if not bad else "")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
