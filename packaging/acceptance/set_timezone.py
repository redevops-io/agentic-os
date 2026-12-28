#!/usr/bin/env python3
"""The time zone a candidate job runs in: set for a verification run (desktop-candidate-acceptance.yml input verify_timezones), recorded always.

    set_timezone.py --variant "windows-x64 (msi)" --spec "windows-x64=Asia/Kolkata,linux-arm64=Asia/Kathmandu" --out zone.json

The spec names a zone per platform (the variant's name before " ("). A platform it does not name keeps the runner's own zone: an empty spec (the
default) changes nothing on any machine, so the qualification itself runs as before. The zone is set for the whole machine, so that every process
the job starts after this step (the app, the browser) has it: Windows `tzutil /s`, Linux `timedatectl set-timezone` and TZ, macOS
`systemsetup -settimezone` and TZ. zone.json records the zone asked for, the one set, and what a new process reads (its abbreviation and offset),
so that which zones actually ran is evidence, not assumption. An unknown zone or platform fails the step."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

PLATFORMS = ("macos-arm64", "windows-x64", "windows-arm64", "linux-amd64", "linux-arm64")
#: the IANA zones a verification run may ask for on Windows, and their Windows ids (tzutil); each a different kind of clock label
WINDOWS_ZONES = {"UTC": "UTC", "Etc/UTC": "UTC", "Asia/Kolkata": "India Standard Time", "Asia/Kathmandu": "Nepal Standard Time",
                 "America/Los_Angeles": "Pacific Standard Time", "America/Sao_Paulo": "E. South America Standard Time",
                 "Europe/Berlin": "W. Europe Standard Time", "Asia/Tokyo": "Tokyo Standard Time", "Pacific/Chatham": "Chatham Islands Standard Time",
                 "America/St_Johns": "Newfoundland Standard Time", "Australia/Adelaide": "Cen. Australia Standard Time"}
ZONE = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+)*$")


def parse(spec: str) -> dict:
    """{platform: zone}; raises ValueError for an unknown platform, a bad zone name or a platform named twice."""
    out = {}
    for part in [p.strip() for p in (spec or "").split(",") if p.strip()]:
        plat, _, zone = part.partition("=")
        plat, zone = plat.strip(), zone.strip()
        if plat not in PLATFORMS:
            raise ValueError(f"{plat!r} is not a platform ({', '.join(PLATFORMS)})")
        if not ZONE.match(zone) or ".." in zone or len(zone) > 64:
            raise ValueError(f"{zone!r} is not an IANA zone name")
        if plat in out:
            raise ValueError(f"{plat} is named twice")
        out[plat] = zone
    return out


def platform_of(variant: str) -> str:
    return variant.split(" (", 1)[0].strip()


def run(cmd: list) -> str:
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} exited {r.returncode}: {(r.stdout + r.stderr)[-400:]}")
    return (r.stdout + r.stderr).strip()


def apply(zone: str) -> str:
    """Set the machine's zone; returns how."""
    if sys.platform == "win32":
        win = WINDOWS_ZONES.get(zone)
        if win is None:
            raise ValueError(f"{zone} has no Windows zone here ({', '.join(sorted(WINDOWS_ZONES))})")
        run(["tzutil", "/s", win])
        return f"tzutil /s {win!r}"
    if sys.platform == "darwin":
        run(["sudo", "systemsetup", "-settimezone", zone])
        how = f"systemsetup -settimezone {zone}"
    else:
        run(["sudo", "timedatectl", "set-timezone", zone])
        how = f"timedatectl set-timezone {zone}"
    if os.environ.get("GITHUB_ENV"):                     # the processes the later steps start read TZ first
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as fh:
            fh.write(f"TZ={zone}\n")
    return how + " and TZ"


def observed() -> dict:
    """What a NEW process reads now (this one's time module was set up before the change)."""
    code = "import time, json; t = time.localtime(); print(json.dumps({'tm_zone': t.tm_zone, 'utc_offset_minutes': t.tm_gmtoff // 60, 'strftime': time.strftime('%Z %z')}))"
    env = dict(os.environ)
    try:
        with open(os.environ.get("GITHUB_ENV", ""), encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("TZ="):
                    env["TZ"] = line[3:].strip()
    except OSError:
        pass
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60, env=env)
    got = json.loads(r.stdout) if r.returncode == 0 else {"error": r.stderr[-300:]}
    if sys.platform == "win32":
        try:
            got["windows_zone"] = run(["tzutil", "/g"])
        except Exception as e:  # noqa: BLE001
            got["windows_zone"] = f"unreadable: {e}"
    return got


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--variant", required=True)
    ap.add_argument("--spec", default="")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        wanted = parse(a.spec).get(platform_of(a.variant), "")
    except ValueError as e:
        print(f"verify_timezones: {e}", file=sys.stderr)
        return 1
    rec = {"variant": a.variant, "platform": platform_of(a.variant), "requested": wanted or "(none: the runner's own zone)", "applied": ""}
    try:
        if wanted:
            rec["applied"] = apply(wanted)
    except (ValueError, RuntimeError, OSError) as e:
        rec["applied"] = f"FAILED: {e}"
        json.dump(rec, open(a.out, "w"), indent=1)
        print(f"the zone {wanted} could not be set: {e}", file=sys.stderr)
        return 1
    rec["observed"] = observed()
    json.dump(rec, open(a.out, "w"), indent=1)
    print("time zone: " + json.dumps(rec))
    return 0


if __name__ == "__main__":
    sys.exit(main())
