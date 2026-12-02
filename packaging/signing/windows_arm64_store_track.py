#!/usr/bin/env python3
"""The Store-track results of the Windows arm64 build, assembled from what its post-sign job and its install smoke produced. Standard library only.

    windows_arm64_store_track.py --post-sign post-sign-results.json --payloads-dir DIR --msi-platform "Arm64;1033" --smoke-msi native_msi.json --smoke-nsis native_nsis.json --out store-track-results.json

The arm64 build is NOT one of the seven variants and never enters their record or manifest; these results go into its own record (presign_record.py make-arm64). Each row is one of
presign_record.ARM64_STORE_TRACK and passes only on its own evidence; a result file that is missing or has a failure makes the row fail."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import presign_record as pr  # noqa: E402
import windows_prebuild_manifest as wpm  # noqa: E402


def smoke_ok(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        s = d.get("summary") or {}
        return bool(s.get("pass")) and s.get("fail") == 0
    except (OSError, ValueError):
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for n in ("post-sign", "payloads-dir", "msi-platform", "smoke-msi", "smoke-nsis", "out"):
        ap.add_argument("--" + n, required=True)
    a = ap.parse_args(argv)
    post = json.loads(Path(a.post_sign).read_text(encoding="utf-8"))
    # exactly the rows the post-sign job writes, each once: an empty or partial list must not pass (all() over no rows is true)
    names = [r.get("name") for r in post.get("results", [])]
    complete = sorted(names) == sorted(wpm.POST_SIGN_ROWS)
    rows = {r["name"]: r["status"] for r in post.get("results", [])}
    sig_ok = complete and rows[wpm.POST_SIGN_ROWS[0]] == "PASS"
    content_ok = complete and all(rows[n] == "PASS" for n in wpm.POST_SIGN_ROWS[1:]) and not post.get("problems")
    machines = []
    for f in sorted(Path(a.payloads_dir).rglob("*.exe")):
        try:
            machines.append((f.name, wpm.pe_machine(f)))
        except wpm.Refuse:
            machines.append((f.name, -1))
    pe_ok = bool(machines) and all(m == 0xAA64 for n, m in machines if "uninstall" not in n.lower() and not n.lower().startswith("nst")) and any(m == 0xAA64 for _, m in machines)
    results = [
        (pr.ARM64_STORE_TRACK[0], sig_ok),
        (pr.ARM64_STORE_TRACK[1], content_ok),
        (pr.ARM64_STORE_TRACK[2], a.msi_platform.startswith("Arm64")),
        (pr.ARM64_STORE_TRACK[3], pe_ok),
        (pr.ARM64_STORE_TRACK[4], smoke_ok(a.smoke_msi)),
        (pr.ARM64_STORE_TRACK[5], smoke_ok(a.smoke_nsis)),
    ]
    out = {"arch": "arm64", "results": [{"check": n, "status": "pass" if ok else "fail"} for n, ok in results]}
    Path(a.out).write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    bad = [n for n, ok in results if not ok]
    for n in bad:
        print("STORE TRACK: not passed: " + n, file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
