#!/usr/bin/env python3
"""The version tags of the redevops-ts publisher (.github/workflows/oci-redevops-ts.yml): never moved, and only put on a digest that is
already in the registry.

  bundle_tags.py absent  REPO:TAG...                       none of the tags exists
  bundle_tags.py promote REPO@sha256:...=REPO:TAG...       tag each digest, in the order given
  bundle_tags.py check   REPO@sha256:...=REPO:TAG...       each tag resolves to its digest

`crane tag` puts the manifest that is already there under another name, byte for byte, so promotion cannot change a digest. "Does not
exist" is only believed when the registry says the manifest or the name is unknown; any other answer refuses. `promote` first looks at
every target and changes nothing if one holds another digest. A target that already holds the wanted digest is left as it is. The
registry has no create-only write, so a tag created by someone else between the look and the write is not detected here; `check`, run
afterwards, fails the run if a tag does not hold the wanted digest.

Standard library and crane; runs as `python3 -I`.
"""
from __future__ import annotations

import re
import subprocess
import sys
import time

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
UNKNOWN = re.compile(r"\b(MANIFEST_UNKNOWN|NAME_UNKNOWN)\b")
ATTEMPTS = 3
PAUSE = 2.0


class Refused(Exception):
    pass


def crane(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["crane", *args], capture_output=True, text=True, timeout=300)


def lookup(ref: str) -> str | None:
    """The digest a reference resolves to, or None when the registry says there is no such manifest."""
    done = crane("digest", ref)
    if done.returncode == 0:
        digest = done.stdout.strip()
        if not DIGEST.fullmatch(digest):
            raise Refused(f"could not tell what {ref} is: the answer is not a digest")
        return digest
    if UNKNOWN.search(done.stderr):
        return None
    last = (done.stderr.strip().splitlines() or ["no message"])[-1]
    raise Refused(f"could not tell whether {ref} exists, so it is treated as existing: {last}")


def absent(refs: list[str]) -> None:
    taken = [ref for ref in refs if lookup(ref) is not None]
    if taken:
        raise Refused(f"{', '.join(taken)} already exists; tags are never moved")
    for ref in refs:
        print(f"free: {ref}")


def pairs(arguments: list[str]) -> list[tuple[str, str, str]]:
    """[(source reference by digest, digest, target tag reference)]; both name the same repository."""
    out = []
    for argument in arguments:
        match = re.fullmatch(r"([^=@]+)@(sha256:[0-9a-f]{64})=([^=@]+):([A-Za-z0-9_][A-Za-z0-9_.-]{0,127})", argument)
        if not match or match.group(1) != match.group(3):
            raise Refused(f"expected REPO@sha256:...=REPO:TAG with one repository, got {argument!r}")
        repo, digest, _, tag = match.groups()
        out.append((f"{repo}@{digest}", digest, f"{repo}:{tag}"))
    return out


def promote(arguments: list[str]) -> None:
    wanted = pairs(arguments)
    for _, digest, target in wanted:                                  # look at everything before changing anything
        held = lookup(target)
        if held not in (None, digest):
            raise Refused(f"{target} already exists with another digest; tags are never moved. Nothing was promoted")
    for source, digest, target in wanted:
        for attempt in range(1, ATTEMPTS + 1):
            held = lookup(target)                                     # again, right before the write
            if held == digest:
                print(f"{target} holds {digest}")
                break
            if held is not None:
                raise Refused(f"{target} appeared with another digest during promotion; tags are never moved")
            done = crane("tag", source, target.rsplit(":", 1)[1])
            if done.returncode == 0 and lookup(target) == digest:
                print(f"promoted {digest} to {target}")
                break
            if attempt == ATTEMPTS:
                last = (done.stderr.strip().splitlines() or ["the tag does not hold the digest"])[-1]
                raise Refused(f"promotion of {target} failed after {ATTEMPTS} attempts: {last}")
            time.sleep(PAUSE)


def check(arguments: list[str]) -> None:
    for _, digest, target in pairs(arguments):
        held = lookup(target)
        if held != digest:
            raise Refused(f"{target} resolves to {held or 'nothing'}, not to the signed {digest}")
        print(f"{target} resolves to {digest}")


def main(argv: list[str]) -> int:
    commands = {"absent": absent, "promote": promote, "check": check}
    if len(argv) < 2 or argv[0] not in commands:
        print("usage: bundle_tags.py absent|promote|check ARGUMENT...", file=sys.stderr)
        return 2
    try:
        commands[argv[0]](argv[1:])
    except Refused as refusal:
        print(refusal, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
