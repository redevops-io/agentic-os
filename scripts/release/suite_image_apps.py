#!/usr/bin/env python3
"""A suite image carries only its own suite's apps, and never an app excluded from the community suite.

  suite_image_apps.py LAYOUT.tar --suite NAME        the OCI layout buildx wrote (type=oci), BEFORE anything is pushed

Lists every file of every layer of every platform in the layout and fails when:

* any path, in any layer and at any depth, has a component that names an excluded app (scripts/check_suite_public.py
  EXCLUDED_APPS; video-ad, whose engine is not public): `video-ad`, or its module form `video_ad` (a folder, a `.py`
  file, a `-x.y.dist-info`, a compiled module, a name that continues with `_` such as `video_ad_engine`), including as
  a whiteout;
* /app/apps holds anything other than the suite's own apps, `_suite-server` and the `SUITE` file. The suite's apps are read
  from agentic_os/suites.py the way scripts/check_suite_public.py reads them (statically, not from the image);
* the layout holds no image, or no /app/apps/_suite-server: an empty listing is not a pass.

This is the build-time half of the exclusion: scripts/check_suite_public.py checks the sources before the build, this checks
what the build produced, whatever code ran during it. A layer that cannot be read (an unknown compression) fails the gate.
Standard library only. Output names paths, never file contents.
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import re
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.dont_write_bytecode = True


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Refused(Exception):
    pass


def _forbidden(excluded) -> re.Pattern:
    names = sorted({n for a in excluded for n in (a.lower(), a.lower().replace("-", "_"))})
    alt = "|".join(re.escape(n) for n in names)
    # the whole component, or the component followed by a suffix (.py, .so, -1.0.dist-info, .cpython-312-x86_64-linux-gnu.so)
    # or by `_` (a module named after it, such as video_ad_engine)
    return re.compile(rf"(?:\.wh\.)?(?:{alt})(?:[._-].*)?")


def layer_paths(data: bytes, media_type: str) -> list[str]:
    if "zstd" in media_type:
        raise Refused(f"a layer is {media_type}, which this gate cannot read")
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            return [m.name for m in tar.getmembers()]
    except (tarfile.TarError, OSError, EOFError) as e:
        raise Refused(f"a layer cannot be read ({type(e).__name__})") from None


def check_paths(paths, suite_apps, excluded) -> list[str]:
    """Findings for one platform's paths (all layers together)."""
    bad = _forbidden(excluded)
    allowed = set(suite_apps) | {"_suite-server", "SUITE"}
    findings, seen_server = [], False
    for raw in paths:
        p = re.sub(r"^(?:\./)+", "", raw).lstrip("/")
        parts = [c for c in p.split("/") if c]
        if any(bad.fullmatch(c.lower()) for c in parts):
            findings.append(f"{p}: names an app excluded from the community suite")
        if parts[:2] == ["app", "apps"] and len(parts) >= 3:
            top = parts[2][4:] if parts[2].startswith(".wh.") else parts[2]
            seen_server |= top == "_suite-server"
            if top not in allowed:
                findings.append(f"{p}: /app/apps/{top} is not an app of this suite")
    if not seen_server:
        findings.append("no /app/apps/_suite-server in the image: this is not a suite image, so it is not a pass")
    return findings


def check_layout(layout: Path, suite: str) -> list[str]:
    chk = _load("check_suite_public", ROOT / "scripts" / "check_suite_public.py")
    gate = _load("image_gate", HERE / "image_gate.py")
    suites = chk._suites()
    if suite not in suites:
        raise Refused(f"unknown suite {suite!r}; one of {sorted(suites)}")
    findings, platforms = [], 0
    with tarfile.open(layout) as tar:
        members = {m.name.lstrip("./"): m for m in tar.getmembers() if m.isfile()}

        def read(digest: str) -> bytes:
            algorithm, _, value = digest.partition(":")
            try:
                return tar.extractfile(members[f"blobs/{algorithm}/{value}"]).read()
            except KeyError:
                raise Refused("the layout is missing a blob") from None

        if "index.json" not in members:
            raise Refused("not an OCI layout (no index.json)")
        for platform, manifest in gate.images(read, json.loads(tar.extractfile(members["index.json"]).read())):
            platforms += 1
            paths = []
            for layer in manifest.get("layers", []):
                paths += layer_paths(read(layer["digest"]), str(layer.get("mediaType", "")))
            findings += [f"{platform}: {f}" for f in check_paths(paths, suites[suite].apps, chk.EXCLUDED_APPS)]
    if not platforms:
        raise Refused("the layout holds no image: that is not a pass")
    return findings


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("layout", type=Path)
    ap.add_argument("--suite", required=True)
    a = ap.parse_args(argv)
    try:
        findings = check_layout(a.layout, a.suite)
    except Refused as e:
        print(f"suite image apps: REFUSED: {e}", file=sys.stderr)
        return 1
    for f in findings[:200]:
        print(f, file=sys.stderr)
    print(f"suite image apps ({a.suite}): {'FAILED, ' + str(len(findings)) + ' finding(s)' if findings else 'ok'}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
