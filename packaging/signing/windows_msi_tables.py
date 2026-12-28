#!/usr/bin/env python3
"""What the MSI says it does, not only which files it holds: its tables, its binary streams and its summary, compared between the qualified unsigned MSI and the final signed one.
Standard library only; the tables are read on a Windows runner by msi_tables_dump.ps1 (the Windows Installer COM object), the binary streams (the custom-action DLL, the icons, the
embedded WebView2 installer) by 7-Zip.

    windows_msi_tables.py compare --unsigned-dump A.json --signed-dump B.json --manifest M --unsigned-streams A.json --signed-streams B.json [--out result.json]

The extracted-files comparison (windows_payload_compare.py) cannot see a changed custom action, property, registry write, service, launch condition or sequence: those live in the
tables. This comparison fails on any difference except the ones listed here, each for a reason:
  * Property ProductCode (a new GUID at every build: the bundler writes Id='*');
  * the summary information's revision number (the package code, a new GUID at every build) and its create and save times;
  * the File table's FileSize of a signable payload (signing appends a signature to the file), and the hashes of the MsiFileHash table (its rows are only counted);
  * the random ids the bundler writes at every build (see _rows): they read '<id>', and a table is compared by what its rows say.
Not covered, and said so: the NSIS setup's own installer script (the 7-Zip build used here does not extract it), and the contents of the cabinet beyond the files in it."""
import argparse
import json
import hashlib
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import windows_prebuild_manifest as wpm  # noqa: E402

HERE = Path(__file__).resolve().parent
ALLOWED_PROPERTIES = {"ProductCode"}
SUMMARY_MAY_DIFFER = {"9", "11", "12", "13"}          # revision number (package code), last printed, create time, last save time


def dump(msi: str) -> dict:
    """The tables and the summary of an MSI, read by msi_tables_dump.ps1 (Windows only)."""
    exe = next((c for c in ("pwsh", "powershell") if subprocess.run(["where" if os.name == "nt" else "which", c], capture_output=True).returncode == 0), None)
    if exe is None:
        raise wpm.Refuse("no PowerShell: the MSI tables are read on a Windows runner")
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "dump.json")
        r = subprocess.run([exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HERE / "msi_tables_dump.ps1"), "-Msi", msi, "-Out", out], capture_output=True, text=True, timeout=600)
        if r.returncode != 0 or not os.path.exists(out):
            raise wpm.Refuse(f"the MSI tables could not be read ({r.returncode}): {(r.stdout + r.stderr)[-400:]}")
        return json.loads(Path(out).read_text(encoding="utf-8-sig"))


def nested(root: str) -> None:
    """What 7-Zip lists for an MSI is flat: the table streams, 'Binary.*', 'Icon.*', the cabinets. A sub-storage (a transform, an embedded storage: `_Storages`) would appear as a folder
    or a path, and this comparison only reads the top level: so it refuses, instead of silently comparing less than the MSI holds. (The real MSI of the trial lists 49 flat entries.)"""
    for p in Path(root).rglob("*"):
        if p.is_dir() or p.parent != Path(root):
            raise wpm.Refuse(f"the MSI holds a sub-storage ({p.relative_to(root)}): this comparison reads the top level only and will not claim to have compared it")
        if p.name.startswith("!_Storages"):
            raise wpm.Refuse("the MSI has a _Storages table stream: embedded storages are not compared")


def streams(seven_zip: str, msi: str) -> Dict[str, str]:
    """sha256 of every binary stream of the MSI that is not a table or a cabinet (Binary.*, Icon.*): what 7-Zip lists as a file and not as a '!Table'."""
    out: Dict[str, str] = {}
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run([seven_zip, "x", "-y", f"-o{tmp}", msi], capture_output=True, text=True)
        if r.returncode != 0:
            raise wpm.Refuse(f"7-Zip could not open the MSI: {(r.stdout + r.stderr)[-300:]}")
        nested(tmp)
        for f in sorted(Path(tmp).iterdir()):
            if f.is_file() and not f.name.startswith(("!", "[")) and not f.name.lower().endswith(".cab"):          # the cabinet's files are compared as files, not as one blob
                out[f.name] = wpm.sha256_file(f)
    if not out:
        raise wpm.Refuse("7-Zip found no binary stream in the MSI")
    return out


def _norm(rows: List[List[str]]) -> List[List[str]]:
    return sorted([[str(c) for c in r] for r in rows])


def _clean(table: dict) -> dict:
    """PowerShell 5.1 unrolls a one-element array: a single column comes back as a string, a single row as a flat list, no row as null."""
    cols = table.get("columns")
    cols = [cols] if isinstance(cols, str) else list(cols or [])
    rows = table.get("rows")
    if rows in (None, {}, ""):
        rows = []
    elif rows and not isinstance(rows[0], list):
        rows = [rows] if len(cols) != 1 else [[r] for r in rows]
    return {"columns": cols, "rows": rows}


RANDOM_ID = re.compile(r"^(?:[A-Za-z]+_)?I[0-9a-f]{32}$")
#: cells that carry nothing but a build's random identity (a component's GUID: new at every build) or the order the files were put in the cabinet: masked
MASKED = {("Component", "ComponentId"): "<guid>", ("File", "Sequence"): "<seq>"}
#: columns that hold 'ShortName|LongName' where the 8.3 short name is made up anew at every build (seen: '2y4d_fpm.md|NOTICES_MISSING.md'): only the long name is compared
SHORT_LONG = {"File": {"FileName"}, "Directory": {"DefaultDir"}, "RemoveFile": {"FileName"}, "Shortcut": {"Name"}}
COUNT_ONLY = {"MsiFileHash"}                  # hashes of files: a signed payload's differs, and the files themselves are compared byte for byte by windows_payload_compare.py
REFINEMENTS = 6


def _prepare(tables: Dict[str, dict]) -> Dict[str, Tuple[List[str], List[List[str]]]]:
    out = {}
    for t, tbl in tables.items():
        if t in COUNT_ONLY:
            continue
        cols = tbl["columns"]
        rows = []
        for r in tbl["rows"]:
            row = []
            for i, c in enumerate(cols):
                v = str(r[i])
                if c in SHORT_LONG.get(t, set()) and "|" in v:
                    v = v.split("|", 1)[1]
                if (t, c) in MASKED:
                    v = MASKED[(t, c)]
                row.append(v)
            rows.append(row)
        out[t] = (cols, rows)
    return out


def normalize(tables: Dict[str, dict], return_labels: bool = False):
    """Every random id the bundler writes (File, Component and Directory ids are 'I' plus 32 random hex digits: tauri-bundler uses Uuid::new_v4) becomes a LABEL that names what it is
    by the graph around it, not a blank: the label of an id is a hash of every row it appears in, with the other ids in those rows replaced by their own labels, refined a few times.
    Two builds of the same sources therefore give the same labels to the same file, component and directory, and a row that is re-pointed to another id (a custom action's source, a
    component's directory, a file's component, a component's key path) reads differently. A cell that is not an id is compared as it is."""
    prepared = _prepare(tables)
    ids = sorted({v for cols, rows in prepared.values() for r in rows for v in r if RANDOM_ID.match(v)})
    occurrences: Dict[str, List[Tuple[str, List[str]]]] = {i: [] for i in ids}
    for t, (cols, rows) in prepared.items():
        size_col = cols.index("FileSize") if t == "File" and "FileSize" in cols else -1       # a signed payload's size differs: it must not change the labels
        for r in rows:
            masked = [("<size>" if k == size_col else v) for k, v in enumerate(r)]
            for v in set(x for x in masked if x in occurrences):
                occurrences[v].append((t, masked))
    label = {i: "" for i in ids}
    for _ in range(REFINEMENTS):
        new = {}
        for i in ids:
            sigs = sorted(t + "|" + "|".join("SELF" if v == i else ("L" + label[v] if v in label else v) for v in row) for t, row in occurrences[i])
            new[i] = hashlib.sha1("\n".join(sigs).encode("utf-8")).hexdigest()[:12]
        label = new
    result = {}
    for t, (cols, rows) in prepared.items():
        result[t] = {"columns": cols, "rows": sorted([["<id:" + label[v] + ">" if v in label else v for v in r] for r in rows])}
    return (result, label) if return_labels else result


GUID = re.compile(r"^\{[0-9A-F]{8}-[0-9A-F]{4}-([45])[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}\}$")


def component_ids(tables: Dict[str, dict]) -> Tuple[List[str], List[str], List[str]]:
    """(problems, version-4 ids, version-5 ids) of the Component table. A component's id is what Windows Installer counts references to: an empty one, a repeated one, the nil GUID or a
    value that is not a version 4 (random) or version 5 (name-based) GUID, as the bundler writes, is refused, not ignored."""
    tbl = tables.get("Component")
    if tbl is None:
        return ["the MSI has no Component table"], [], []
    cols = tbl["columns"]
    if "ComponentId" not in cols:
        return ["the Component table has no ComponentId column"], [], []
    ci = cols.index("ComponentId")
    problems: List[str] = []
    v4: List[str] = []
    v5: List[str] = []
    seen = set()
    for r in tbl["rows"]:
        g = str(r[ci])
        m = GUID.match(g)
        if not g:
            problems.append(f"component {r[0]}: an empty ComponentId")
        elif g in seen:
            problems.append(f"component {r[0]}: the ComponentId {g} is used twice")
        elif g == "{00000000-0000-0000-0000-000000000000}" or not m:
            problems.append(f"component {r[0]}: the ComponentId {g!r} is not a version 4 or version 5 GUID")
        else:
            (v4 if m.group(1) == "4" else v5).append(g)
        seen.add(g)
    return problems, sorted(v4), sorted(v5)


def md5_parts(data_md5: bytes) -> List[str]:
    """What MsiFileHash stores for a file: its MD5 as four little-endian signed 32-bit integers (checked against the real MSI of the trial)."""
    return [str(x) for x in struct.unpack("<4i", data_md5)]


def file_members(tables: Dict[str, dict], members: Dict[str, str], md5s: Optional[Dict[str, bytes]] = None) -> Tuple[Dict[str, str], List[str]]:
    """The mapping 'which file holds which content': every File row's key names its member in the cabinet (7-Zip lists the cabinet's files under the File keys), and the key is labelled by
    the reference graph (windows_msi_tables.normalize), so the same file in two builds has the same label. Returns ({label: sha256 of the content}, problems). With md5s (the MD5 of each
    member), every MsiFileHash row must also be the MD5 of the content it names: the hashes are derived from the files, so they are checked against them, not counted."""
    problems: List[str] = []
    ft = tables.get("File")
    if ft is None:
        return {}, ["the MSI has no File table"]
    _, label = normalize({t: _clean(v) for t, v in tables.items() if t in ("File", "Component", "Directory", "FeatureComponents", "CustomAction", "Shortcut", "RemoveFile", "Registry")}, True)
    ft = _clean(ft)
    ki = ft["columns"].index("File")
    keys = [str(r[ki]) for r in ft["rows"]]
    mapping: Dict[str, str] = {}
    for k in keys:
        if k not in members:
            problems.append(f"file {k}: no member of that name in the cabinet")
            continue
        lab = label.get(k, k)
        if lab in mapping:
            problems.append(f"file {k}: another file has the same label ({lab})")
        mapping[lab] = members[k]
    for m in sorted(set(members) - set(keys)):
        problems.append(f"cabinet member {m}: no File row names it")
    ht = tables.get("MsiFileHash")
    if md5s is not None and ht is not None:
        ht = _clean(ht)
        hc = ht["columns"]
        fi = hc.index("File_")
        parts = [hc.index(f"HashPart{i}") for i in (1, 2, 3, 4)]
        for r in ht["rows"]:
            k = str(r[fi])
            if k not in md5s:
                problems.append(f"MsiFileHash {k}: no cabinet member to compare it with")
            elif [str(r[i]) for i in parts] != md5_parts(md5s[k]):
                problems.append(f"MsiFileHash {k}: the stored hash is not the MD5 of the file's content")
    return mapping, problems


def compare(unsigned: dict, signed: dict, manifest: dict, unsigned_streams: Optional[Dict[str, str]] = None, signed_streams: Optional[Dict[str, str]] = None) -> dict:
    problems: List[str] = []
    ut = {k: _clean(v) for k, v in (unsigned.get("tables") or {}).items()}
    st = {k: _clean(v) for k, v in (signed.get("tables") or {}).items()}
    if not ut or not st:
        problems.append("a table dump is empty: the MSI was not read")
    for t in sorted(set(ut) - set(st)):
        problems.append(f"table {t}: missing from the signed MSI")
    for t in sorted(set(st) - set(ut)):
        problems.append(f"table {t}: not in the qualified MSI")
    payload_sizes = {int(p["size"]) for p in manifest.get("payloads", [])}
    payload_file_rows = 0
    cu, cs_ = component_ids(ut), component_ids(st)
    problems += [f"qualified MSI: {p}" for p in cu[0]] + [f"repackaged MSI: {p}" for p in cs_[0]]
    if not cu[0] and not cs_[0] and (cu[2] != cs_[2] or len(cu[1]) != len(cs_[1])):
        problems.append("table Component: the version-5 (name-based) ComponentIds are not the same, or the number of random ones differs")
    common = sorted(set(ut) & set(st))
    for t in common:
        if ut[t]["columns"] != st[t]["columns"]:
            problems.append(f"table {t}: its columns differ")
    nu, ns = normalize({t: ut[t] for t in common}), normalize({t: st[t] for t in common})
    for t in common:
        if ut[t]["columns"] != st[t]["columns"]:
            continue
        if t in COUNT_ONLY:
            if len(ut[t]["rows"]) != len(st[t]["rows"]):
                problems.append(f"table {t}: {len(ut[t]['rows'])} rows became {len(st[t]['rows'])}")
            continue
        ur, sr = nu[t]["rows"], ns[t]["rows"]
        if t == "Property":
            for rows in (ur, sr):
                rows[:] = [r if r[0] not in ALLOWED_PROPERTIES else [r[0], "<allowed to differ>"] for r in rows]
            ur, sr = sorted(ur), sorted(sr)
        if t == "File":
            cols = ut[t]["columns"]
            si = cols.index("FileSize")
            seq_u = sorted(int(r[cols.index("Sequence")]) for r in ut[t]["rows"] if str(r[cols.index("Sequence")]).isdigit())
            seq_s = sorted(int(r[cols.index("Sequence")]) for r in st[t]["rows"] if str(r[cols.index("Sequence")]).isdigit())
            if seq_u != seq_s:
                problems.append("table File: the cabinet sequence numbers are not the same set")
            groups_u: Dict[tuple, List[int]] = {}
            groups_s: Dict[tuple, List[int]] = {}
            for rows, groups in ((ur, groups_u), (sr, groups_s)):
                for r in rows:
                    groups.setdefault(tuple(r[:si] + r[si + 1:]), []).append(int(r[si]) if str(r[si]).isdigit() else -1)
            ok = set(groups_u) == set(groups_s)
            if ok:
                for k in groups_u:
                    a, b = sorted(groups_u[k]), sorted(groups_s[k])
                    if len(a) != len(b):
                        ok = False
                        break
                    for x, y in zip(a, b):
                        if x != y:
                            if x in payload_sizes and y > x:
                                payload_file_rows += 1
                            else:
                                ok = False
            if not ok:
                only_u = [list(k) for k in groups_u if k not in groups_s][:3]
                only_s = [list(k) for k in groups_s if k not in groups_u][:3]
                problems.append(f"table File: differs beyond the signed payloads' sizes (qualified only: {only_u}; signed only: {only_s}; or a size that is not a payload's)")
            continue
        if ur != sr:
            only_u = [r for r in ur if r not in sr][:3]
            only_s = [r for r in sr if r not in ur][:3]
            problems.append(f"table {t}: differs (qualified only: {only_u}; signed only: {only_s})")
    us, ss = unsigned.get("summary") or {}, signed.get("summary") or {}
    for k in sorted(set(us) | set(ss)):
        if k not in SUMMARY_MAY_DIFFER and us.get(k) != ss.get(k):
            problems.append(f"summary property {k}: {us.get(k)!r} became {ss.get(k)!r}")
    if unsigned_streams is not None or signed_streams is not None:
        a, b = unsigned_streams or {}, signed_streams or {}
        for n in sorted(set(a) - set(b)):
            problems.append(f"binary stream {n}: missing from the signed MSI")
        for n in sorted(set(b) - set(a)):
            problems.append(f"binary stream {n}: not in the qualified MSI")
        for n in sorted(set(a) & set(b)):
            if a[n] != b[n]:
                problems.append(f"binary stream {n}: changed ({a[n][:12]} -> {b[n][:12]})")
        if not a or not b:
            problems.append("no binary stream was compared")
    return {"tables_compared": len(set(ut) & set(st)), "streams_compared": len(set(unsigned_streams or {}) & set(signed_streams or {})), "payload_file_rows": payload_file_rows,
            "problems": problems, "ok": not problems}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    for n in ("unsigned-dump", "signed-dump", "manifest"):
        c.add_argument("--" + n, required=True)
    for n in ("unsigned-streams", "signed-streams", "out"):
        c.add_argument("--" + n)
    a = ap.parse_args(argv)
    load = lambda p: json.loads(Path(p).read_text(encoding="utf-8"))  # noqa: E731
    r = compare(load(a.unsigned_dump), load(a.signed_dump), load(a.manifest), load(a.unsigned_streams) if a.unsigned_streams else None, load(a.signed_streams) if a.signed_streams else None)
    if a.out:
        Path(a.out).write_text(json.dumps(r, indent=1) + "\n", encoding="utf-8")
    for p in r["problems"]:
        print("MSI TABLES: " + p, file=sys.stderr)
    print(f"msi tables: {r['tables_compared']} tables, {r['streams_compared']} binary streams, {len(r['problems'])} problems")
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
