#!/usr/bin/env python3
"""Write tested.json beside a hand-run gate's result: the bytes it ran on, hashed by this script and not typed by a person.

    tested_json.py OUT_DIR INSTALLER [--sidecar PATH]

``installer_sha256`` is the installer the sidecar or app came from (the retention check compares it with the frozen candidate for the unsigned gates and with the signed files for
the signed ones); ``sidecar_sha256`` is the binary a harness started, when there is one. Standard library only."""
import argparse
import hashlib
import json
import os
import sys


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out_dir")
    ap.add_argument("installer")
    ap.add_argument("--sidecar")
    a = ap.parse_args(argv)
    for p in [a.installer] + ([a.sidecar] if a.sidecar else []):
        if not os.path.isfile(p):
            print(f"tested_json: {p} is not a file: nothing was written", file=sys.stderr)
            return 2
    doc = {"artifact": os.path.basename(a.installer), "sha256": sha256(a.installer), "installer_sha256": sha256(a.installer)}
    if a.sidecar:
        doc["sidecar_sha256"] = sha256(a.sidecar)
    os.makedirs(a.out_dir, exist_ok=True)
    with open(os.path.join(a.out_dir, "tested.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
        f.write("\n")
    print(json.dumps(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
