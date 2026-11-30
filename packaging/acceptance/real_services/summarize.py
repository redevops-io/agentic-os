"""Combine one run's evidence files into a summary: what ran against which real service, how many checks passed, which operations, which images."""
import glob
import json
import os
import sys

ev = sys.argv[1]
out = {"run": os.path.basename(ev.rstrip("/")), "parts": {}, "images": {}, "docker_others": "", "leftover": ""}
for path in sorted(glob.glob(os.path.join(ev, "*.json"))):
    name = os.path.basename(path)
    if name in ("summary.json", "twenty_setup.json", "chatwoot_setup.json"):
        continue
    try:
        d = json.load(open(path))
    except ValueError:
        continue
    if "checks" not in d:
        continue
    ops = sorted({o for c in d["checks"] for o in (c.get("operations") or "").split(",") if o})
    out["parts"][name] = {"service": d.get("service"), "passed": d["passed"], "total": d["total"], "operations_exercised_against_the_real_service": ops,
                          "failed": [c["id"] for c in d["checks"] if not c["ok"]]}
for f in glob.glob(os.path.join(ev, "images_*.txt")):
    out["images"][os.path.basename(f)[7:-4]] = [l.strip() for l in open(f) if l.strip()]
for k, f in (("docker_others", "docker_others_verdict.txt"), ("leftover", "leftover_after_teardown.txt")):
    p = os.path.join(ev, f)
    out[k] = open(p).read().strip() if os.path.exists(p) else "(not yet written: teardown runs after this summary)"
out["all_passed"] = bool(out["parts"]) and all(not p["failed"] for p in out["parts"].values())
print(json.dumps(out, indent=1))
