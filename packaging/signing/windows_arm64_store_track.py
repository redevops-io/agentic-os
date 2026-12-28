#!/usr/bin/env python3
"""The checks of the Windows arm64 (Store track) build, before and after signing. Standard library only.

    windows_arm64_store_track.py presign --manifest prebuild-manifest.json --installers DIR --payloads DIR --out arm64-presign-checks.json
    windows_arm64_store_track.py --post-sign post-sign-results.json --payloads-dir DIR --msi-platform "Arm64;1033" --smoke-msi native_msi.json --smoke-nsis native_nsis.json --out store-track-results.json

The arm64 build is NOT one of the seven variants and never enters their record or manifest.

`presign` runs on the UNSIGNED prebuild bytes, before anything is signed: the rows of presign_record.ARM64_PRESIGN (the MSI's platform, read from its summary
information, and the PE machine of the launchers, the sidecar and the agent helper). Its output goes into the arm64 pre-sign record (presign_record.py make-arm64), which the signing
workflow's guard verifies. The other form runs in the signing workflow's own install-smoke job, on the SIGNED bytes: every row of presign_record.ARM64_STORE_TRACK, each
on its own evidence; a result file that is missing or has a failure makes the row fail and the job fail. Only a signing run whose arm64-store-track results have every
row passed may be uploaded to the Store; those rows cannot be in the pre-sign record, because they need the signed files."""
import argparse
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import presign_record as pr  # noqa: E402
import windows_prebuild_manifest as wpm  # noqa: E402


CFB_MAGIC = b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"
ENDOFCHAIN = 0xFFFFFFFE
SUMMARY = "\x05SummaryInformation"


def msi_template(path) -> str:
    """The Template property (PID 7, "<platform>;<languages>") of an MSI's summary information, read from the compound file itself (MS-CFB, MS-OLEPS)."""
    with open(path, "rb") as f:
        hdr = f.read(512)
        if len(hdr) < 512 or hdr[:8] != CFB_MAGIC:
            raise wpm.Refuse(f"{path} is not a compound file (an MSI)")
        u16 = lambda b, o: struct.unpack_from("<H", b, o)[0]  # noqa: E731
        u32 = lambda b, o: struct.unpack_from("<I", b, o)[0]  # noqa: E731
        ss, mss = 1 << u16(hdr, 0x1E), 1 << u16(hdr, 0x20)
        nfat, dir_start, cutoff, minifat_start, difat_next, ndifat = (u32(hdr, o) for o in (0x2C, 0x30, 0x38, 0x3C, 0x44, 0x48))

        def sector(n):
            f.seek((n + 1) * ss)
            b = f.read(ss)
            if len(b) != ss:
                raise wpm.Refuse(f"{path}: sector {n} is past the end of the file")
            return b

        fat_sectors = [u32(hdr, 0x4C + 4 * i) for i in range(109)]
        for _ in range(ndifat):
            if difat_next >= ENDOFCHAIN:
                break
            d = sector(difat_next)
            fat_sectors += [u32(d, 4 * i) for i in range(ss // 4 - 1)]
            difat_next = u32(d, ss - 4)
        fat = []
        for n in fat_sectors[:nfat]:
            b = sector(n)
            fat += [u32(b, 4 * i) for i in range(ss // 4)]

        def chain(start, table):
            out = []
            while start < ENDOFCHAIN:
                if start >= len(table) or len(out) > len(table):
                    raise wpm.Refuse(f"{path}: a broken sector chain")
                out.append(start)
                start = table[start]
            return out

        dirs = b"".join(sector(n) for n in chain(dir_start, fat))
        entries = []
        for i in range(len(dirs) // 128):
            e = dirs[128 * i:128 * (i + 1)]
            nlen = u16(e, 0x40)
            entries.append((e[:max(nlen - 2, 0)].decode("utf-16-le", "replace"), e[0x42], u32(e, 0x74), u32(e, 0x78)))
        found = [e for e in entries if e[0] == SUMMARY and e[1] == 2]
        if len(found) != 1:
            raise wpm.Refuse(f"{path}: no single summary information stream")
        _, _, start, size = found[0]
        if size < cutoff:
            root = entries[0]
            ministream = b"".join(sector(n) for n in chain(root[2], fat))
            minifat = []
            for n in chain(minifat_start, fat):
                b = sector(n)
                minifat += [u32(b, 4 * i) for i in range(ss // 4)]
            data = b"".join(ministream[m * mss:(m + 1) * mss] for m in chain(start, minifat))[:size]
        else:
            data = b"".join(sector(n) for n in chain(start, fat))[:size]
    if len(data) < 0x30 or u16(data, 0) != 0xFFFE:
        raise wpm.Refuse(f"{path}: the summary information is not a property set")
    off = u32(data, 0x2C)
    count = u32(data, off + 4)
    for i in range(count):
        pid, poff = u32(data, off + 8 + 8 * i), u32(data, off + 12 + 8 * i)
        if pid != 7:
            continue
        vt, n = u32(data, off + poff), u32(data, off + poff + 4)
        raw = data[off + poff + 8:off + poff + 8 + (2 * n if vt == 0x1F else n)]
        return (raw.decode("utf-16-le") if vt == 0x1F else raw.decode("latin-1")).rstrip("\0")
    raise wpm.Refuse(f"{path}: the summary information has no Template property")


def presign(argv) -> int:
    """The pre-sign rows, on the unsigned prebuild: the installers and payloads must be the manifest's, byte for byte."""
    ap = argparse.ArgumentParser(prog="windows_arm64_store_track.py presign")
    for n in ("manifest", "installers", "payloads", "out"):
        ap.add_argument("--" + n, required=True)
    a = ap.parse_args(argv)
    m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    if m.get("arch") != "arm64":
        raise wpm.Refuse("not an arm64 prebuild manifest")
    for kind in ("msi", "nsis"):
        inst = Path(a.installers) / m["installers"][kind]["name"]
        if not inst.is_file() or wpm.sha256_file(inst) != m["installers"][kind]["sha256"]:
            raise wpm.Refuse(f"the {kind} installer in {a.installers} is not the manifest's")
    template = msi_template(Path(a.installers) / m["installers"]["msi"]["name"])
    machines = {}
    for p in m["payloads"]:
        if not (p["role"] in ("sidecar", "helper") or p["role"].startswith("launcher")):
            continue                                                 # the NSIS uninstaller is an x86 stub by design (NSIS); it is checked after signing like every payload
        f = Path(a.payloads) / p["name"]
        if not f.is_file() or wpm.sha256_file(f) != p["sha256"]:
            raise wpm.Refuse(f"payload {p['name']} in {a.payloads} is not the manifest's")
        machines[p["role"]] = wpm.pe_machine(f)
    # the agent helper rails-mcp ships in every build: an arm64 build without it, or with an x64 one, does not pass (the row keeps its recorded name)
    pe_ok = "sidecar" in machines and "helper" in machines and any(r.startswith("launcher") for r in machines) and all(v == 0xAA64 for v in machines.values())
    results = [(pr.ARM64_PRESIGN[0], template.split(";")[0] == "Arm64"), (pr.ARM64_PRESIGN[1], pe_ok)]
    out = {"arch": "arm64", "stage": "presign", "manifest_sha256": wpm.sha256_file(a.manifest), "msi_template": template,
           "pe_machines": {r: hex(v) for r, v in sorted(machines.items())}, "results": [{"check": n, "status": "pass" if ok else "fail"} for n, ok in results]}
    Path(a.out).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    bad = [n for n, ok in results if not ok]
    for n in bad:
        print("ARM64 PRE-SIGN: not passed: " + n, file=sys.stderr)
    return 1 if bad else 0


def smoke_ok(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        s = d.get("summary") or {}
        return bool(s.get("pass")) and s.get("fail") == 0
    except (OSError, ValueError):
        return False


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["presign"]:
        try:
            return presign(argv[1:])
        except (wpm.Refuse, OSError, ValueError, KeyError) as e:
            print(f"ARM64 PRE-SIGN: refused: {e}", file=sys.stderr)
            return 2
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
