"""Scan files to be published for the owner's local account name and home paths, recursively inside containers.

usage: privacy_scan.py ACCOUNT TERMS_FILE OUT_JSON FILE...
TERMS_FILE holds one personal term per line (names, a mail local part, a home folder): the owner's file, kept outside the repository. At least two terms besides the
account name are required, and the scan first proves it can find each of them (a planted copy in a zip), so a scan with no terms or a broken matcher cannot report "clean".
Looks into: dmg (mounted read-only AND the raw decompressed image), deb (ar + tar), AppImage (squashfs), msi (msiextract), NSIS exe (7zz),
zip / wheel, gzip / xz / zstd-compressed tar, and PyInstaller one-file executables (every CArchive entry decompressed, and every module of the
PYZ). Every file and every extracted member is searched as bytes (UTF-8 and UTF-16LE, case-insensitive). Extracted content is only read."""
import gzip, hashlib, io, json, lzma, marshal, os, re, shutil, struct, subprocess, sys, tarfile, tempfile, zipfile, zlib

ACCOUNT, TERMS_FILE, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
FILES = sys.argv[4:]
EXTRA = [t.strip() for t in open(TERMS_FILE, encoding="utf-8").read().splitlines() if t.strip() and not t.startswith("#")]
if len(EXTRA) < 2 or not ACCOUNT.strip() or not FILES:
    sys.exit("privacy_scan: an account, at least two personal terms in the terms file, and at least one file are required: a scan with nothing to look for is not a scan")
PATS = {}
for word in [ACCOUNT, "/Users/" + ACCOUNT, "\\Users\\" + ACCOUNT] + EXTRA:
    PATS[word] = re.compile(re.escape(word.encode()), re.I)
    PATS[word + " (utf-16)"] = re.compile(re.escape(word.encode("utf-16-le")), re.I)
OTHER = re.compile(rb"/Users/([A-Za-z0-9._-]{1,40})")          # every /Users/<name>, to show whose they are
#: credential shapes. A PEM header alone is in every TLS library, so a private key counts only with a key body after it.
CREDS = {
    "private-key-with-body": re.compile(rb"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----(?:\r?\n|\\n)(?:[A-Za-z0-9-]+: [^\n]*\r?\n)*\r?\n?[A-Za-z0-9+/=]{40,}"),
    "github-token": re.compile(rb"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}(?![A-Za-z0-9])|github_pat_[A-Za-z0-9_]{70,}"),
    "aws-access-key-id": re.compile(rb"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])"),
    "openai-or-anthropic-key": re.compile(rb"(?<![A-Za-z0-9_-])sk-(?:ant-|proj-)?[A-Za-z0-9_-]{40,}"),
    "slack-token": re.compile(rb"xox[baprs]-[0-9]{8,}-[0-9A-Za-z-]{16,}"),
    "jwt": re.compile(rb"eyJ[A-Za-z0-9_-]{16,}\.eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"),
    "google-api-key": re.compile(rb"AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"),
    "stripe-live-key": re.compile(rb"(?:sk|rk)_live_[0-9A-Za-z]{20,}"),
    "azure-storage-key": re.compile(rb"AccountKey=[A-Za-z0-9+/]{60,}={0,2}"),
}
cred_hits = []
hits, other, errors, stats = [], {}, [], {"scanned": 0, "bytes": 0, "containers": {}}

# The owner-approved EXACT PINS of the publication gate (scripts/release/privacy_scan.py, "EXACT PINS": PX-3, the authorship paragraph of this
# repository's own LICENSE.md, PX-5 (b), the context-runtime 0.7.1 licence paragraph inside the frozen desktop notices files, and PX-6, the context-runtime
# 0.7.5 authorship paragraph as a whole paragraph inside a licence/notices member of a desktop installer, owner decision W1-b) are read from
# that module, never restated here: one list of pins, reviewed in one place, expiring on its PINS_REVIEW_BY. They hide those exact bytes from the
# identity terms only, and only inside a desktop installer named on the command line; the credential shapes always read the unchanged bytes.
_REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir))


def _release_scanner():
    import datetime, importlib.util
    spec = importlib.util.spec_from_file_location("redevops_release_privacy_scan", os.path.join(_REPO, "scripts", "release", "privacy_scan.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod                     # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(mod)
    return mod, datetime.date.today() < datetime.date.fromisoformat(mod.PINS_REVIEW_BY)


REL, PINS_CURRENT = _release_scanner()
OWN_PASSAGE_PINNED = REL.license_passage(__import__("pathlib").Path(_REPO) / "LICENSE.md") is not None   # PX-3 holds only while LICENSE.md carries a pinned wording
pins_applied = {}


def identity_view(data, where):
    """`data` as the identity terms see it: the pinned paragraphs blanked (same pins, same matching as the publication gate), nothing else."""
    if not PINS_CURRENT or not where.split("!")[0].lower().endswith(REL.DESKTOP_INSTALLER_SUFFIXES):
        return data
    leaf = where.split("!")[-1].replace("\\", "/")
    leaf = leaf[4:] if leaf.startswith(("pyi:", "pyz:")) else leaf
    spans = []
    for pin in REL.NOTICES_FILE_PINS + REL.INSTALLER_LICENCE_PINS:    # PX-5 (b) and (c)
        whole = leaf == pin.member or leaf.endswith("/" + pin.member)   # whole=True: the member must be the pinned file; else the pinned file's whole span must be in these bytes
        spans += REL.pin_spans(data, pin, whole_file=whole)
    if spans:
        pins_applied["PX-5"] = pins_applied.get("PX-5", 0) + len(spans)
        data = REL.blanked(data, spans)
    if OWN_PASSAGE_PINNED and "!" in where and leaf.rsplit("/", 1)[-1].lower() in REL.NOTICE_NAMES:   # PX-6: licence/notices members only
        stripped, n = REL.licence_passage_blanked(data, REL.NOTICES_PASSAGE_SHA256)
        if n:
            pins_applied["PX-6"] = pins_applied.get("PX-6", 0) + n
            data = stripped
    if OWN_PASSAGE_PINNED:
        stripped = REL.without_licence_passage(data)
        if stripped is not data:
            pins_applied["PX-3"] = pins_applied.get("PX-3", 0) + 1
            data = stripped
    return data


def note(kind):
    stats["containers"][kind] = stats["containers"].get(kind, 0) + 1


def scan_bytes(data, where):
    stats["scanned"] += 1
    stats["bytes"] += len(data)
    ident = identity_view(data, where)
    for name, rx in PATS.items():
        n = 0
        first = None
        for m in rx.finditer(ident):
            n += 1
            if first is None:
                first = ident[max(0, m.start() - 60): m.end() + 60]
        if n:
            hits.append({"where": where, "pattern": name, "count": n, "context": first.decode("latin-1")})
    text = b"\x00" not in data
    for name, rx in CREDS.items():
        if name == "private-key-with-body" and not text:     # as the publication gate (KEY_WITH_BODY, installers): only a TEXT member; libraries such as libgnutls embed self-test keys
            continue
        found = [m.group(0) for m in rx.finditer(data)]
        if found:                                            # the value itself is never written out: only its digest and a short prefix
            cred_hits.append({"where": where, "kind": name, "count": len(found),
                              "samples": [{"prefix": f[:12].decode("latin-1"), "sha256": hashlib.sha256(f).hexdigest()[:16], "length": len(f)} for f in found[:3]]})
    for m in OTHER.finditer(data):
        who = m.group(1).decode("latin-1")
        other.setdefault(who, {"count": 0, "first": where})
        other[who]["count"] += 1


def run(*a):
    return subprocess.run(a, capture_output=True)


def walk_dir(d, where, depth):
    for root, dirs, files in os.walk(d):
        for n in dirs + files:
            p = os.path.join(root, n)
            rel = os.path.relpath(p, d)
            scan_bytes(rel.encode("utf-8", "surrogateescape"), where + " [name] " + rel) if (ACCOUNT in rel.lower()) else None
            if os.path.islink(p):
                scan_bytes(os.readlink(p).encode(), where + " [link] " + rel)
            elif os.path.isfile(p):
                visit_file(p, where + "!" + rel, depth + 1)


def pyinstaller(data, where):
    magic = b"MEI\x0c\x0b\n\x0b\x0e"
    i = data.rfind(magic)
    if i < 0:
        return False
    try:
        pkg_len, toc_pos, toc_len, _ = struct.unpack_from("!IIII", data, i + 8)
        start = i + 24 + 64 - pkg_len
        toc = data[start + toc_pos: start + toc_pos + toc_len]
        k = 0
        n = 0
        while k < len(toc):
            el, dp, dl, ul, fl, tc = struct.unpack_from("!IIIIBc", toc, k)
            name = toc[k + 18:k + el].split(b"\0")[0].decode("utf8", "replace")
            k += el
            raw = data[start + dp:start + dp + dl]
            member = zlib.decompress(raw) if fl == 1 else raw
            n += 1
            scan_bytes(member, where + "!pyi:" + name)
            if member[:4] == b"PYZ\0":
                pyz(member, where + "!pyi:" + name)
            elif name.endswith((".zip", ".whl")) or member[:4] == b"PK\x03\x04":
                visit_bytes(member, where + "!pyi:" + name, 3)
        note("pyinstaller")
        stats["containers"]["pyinstaller_entries"] = stats["containers"].get("pyinstaller_entries", 0) + n
        return True
    except Exception as e:  # noqa: BLE001
        errors.append({"where": where, "error": "pyinstaller: %r" % e})
        return False


def pyz(blob, where):
    """The PYZ of a PyInstaller archive: header, then zlib-compressed marshalled code objects; the table of contents is a marshalled list."""
    try:
        toc_pos = struct.unpack_from("!I", blob, 8)[0]
        toc = marshal.loads(blob[toc_pos:])           # a list of (name, (typecode, position, length)): plain data, no code is run
        items = toc.items() if isinstance(toc, dict) else toc
        n = 0
        for name, (_, pos, length) in items:
            member = zlib.decompress(blob[pos:pos + length]) if length else b""
            scan_bytes(member, where + "!pyz:" + str(name))
            n += 1
        stats["containers"]["pyz_modules"] = stats["containers"].get("pyz_modules", 0) + n
    except Exception as e:  # noqa: BLE001
        errors.append({"where": where, "error": "pyz: %r" % e})


def visit_bytes(data, where, depth):
    if depth > 6:
        return
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                note("zip")
                for info in z.infolist():
                    if not info.is_dir():
                        m = z.read(info)
                        scan_bytes(info.filename.encode(), where + " [zipname]")
                        scan_bytes(m, where + "!" + info.filename)
                        visit_bytes(m, where + "!" + info.filename, depth + 1)
        except Exception as e:  # noqa: BLE001
            errors.append({"where": where, "error": "zip: %r" % e})
    elif data[:2] == b"\x1f\x8b":
        try:
            m = gzip.decompress(data)
            note("gzip")
            scan_bytes(m, where + "!gunzip")
            visit_bytes(m, where + "!gunzip", depth + 1)
        except Exception as e:  # noqa: BLE001
            errors.append({"where": where, "error": "gzip: %r" % e})
    elif data[257:262] == b"ustar":
        try:
            with tarfile.open(fileobj=io.BytesIO(data)) as t:
                note("tar")
                for mi in t:
                    scan_bytes(("%s %s %s %s" % (mi.name, mi.uname, mi.gname, mi.linkname)).encode(), where + " [tar header] " + mi.name)
                    if mi.isfile():
                        m = t.extractfile(mi).read()
                        scan_bytes(m, where + "!" + mi.name)
                        visit_bytes(m, where + "!" + mi.name, depth + 1)
        except Exception as e:  # noqa: BLE001
            errors.append({"where": where, "error": "tar: %r" % e})


def visit_file(path, where, depth):
    if depth > 6:
        return
    with open(path, "rb") as f:
        data = f.read()
    scan_bytes(data, where)
    low = path.lower()
    tmp = None
    try:
        if low.endswith(".dmg") and depth == 0:
            tmp = tempfile.mkdtemp(prefix="pscan-", dir=None)
            raw = os.path.join(tmp, "raw.cdr")
            r = run("hdiutil", "convert", path, "-format", "UDTO", "-o", raw[:-4])
            if r.returncode == 0:
                note("dmg raw image")
                with open(raw, "rb") as f:
                    scan_bytes(f.read(), where + "!raw-decompressed-image")
            else:
                errors.append({"where": where, "error": "hdiutil convert: " + r.stderr.decode()[-200:]})
            mnt = os.path.join(tmp, "mnt")
            os.mkdir(mnt)
            r = run("hdiutil", "attach", "-readonly", "-nobrowse", "-noverify", "-noautoopen", "-mountpoint", mnt, path)
            if r.returncode == 0:
                try:
                    note("dmg mounted")
                    walk_dir(mnt, where, depth)
                finally:
                    run("hdiutil", "detach", mnt, "-quiet")
            else:
                errors.append({"where": where, "error": "hdiutil attach: " + r.stderr.decode()[-200:]})
        elif low.endswith(".deb"):
            tmp = tempfile.mkdtemp(prefix="pscan-", dir=None)
            r = subprocess.run(["ar", "x", os.path.abspath(path)], cwd=tmp, capture_output=True)
            if r.returncode:
                errors.append({"where": where, "error": "ar: " + r.stderr.decode()[-200:]})
            note("deb")
            for n in sorted(os.listdir(tmp)):
                p = os.path.join(tmp, n)
                if ".tar" in n:
                    x = os.path.join(tmp, n + ".d")
                    os.mkdir(x)
                    with open(p, "rb") as f:
                        blob = f.read()
                    scan_bytes(blob, where + "!" + n)
                    if n.endswith(".zst"):
                        blob = run("zstd", "-dc", p).stdout
                    elif n.endswith(".gz"):
                        blob = gzip.decompress(blob)
                    elif n.endswith(".xz"):
                        blob = lzma.decompress(blob)
                    scan_bytes(blob, where + "!" + n + " (decompressed)")
                    with tarfile.open(fileobj=io.BytesIO(blob)) as t:
                        note("tar")
                        for mi in t:
                            scan_bytes(("%s %s %s %s" % (mi.name, mi.uname, mi.gname, mi.linkname)).encode(), where + " [tar header] " + mi.name)
                            if mi.isfile():
                                m = t.extractfile(mi).read()
                                q = os.path.join(x, hashlib.sha256(mi.name.encode()).hexdigest()[:24])
                                with open(q, "wb") as out:
                                    out.write(m)
                                visit_file(q, where + "!" + mi.name, depth + 1)
                else:
                    visit_file(p, where + "!" + n, depth + 1)
        elif low.endswith(".appimage"):
            tmp = tempfile.mkdtemp(prefix="pscan-", dir=None)
            offs = [m.start() for m in re.finditer(b"hsqs", data)]
            ok = False
            for off in offs:
                sq = os.path.join(tmp, "fs.sqfs")
                with open(sq, "wb") as f:
                    f.write(data[off:])
                x = os.path.join(tmp, "root")
                shutil.rmtree(x, ignore_errors=True)
                r = run("7zz", "x", "-y", "-snl", "-o" + x, sq)
                if os.path.isdir(x) and sum(len(f) for _, _, f in os.walk(x)) > 20:
                    ok = True
                    note("appimage squashfs")
                    stats["containers"]["appimage_files"] = stats["containers"].get("appimage_files", 0) + sum(len(f) for _, _, f in os.walk(x))
                    if r.returncode:
                        errors.append({"where": where, "error": "7zz exit %d: %s" % (r.returncode, (r.stderr or r.stdout).decode(errors="replace")[-300:])})
                    walk_dir(x, where, depth)
                    break
            if not ok:
                errors.append({"where": where, "error": "could not unpack the AppImage's squashfs"})
        elif low.endswith(".msi"):
            tmp = tempfile.mkdtemp(prefix="pscan-", dir=None)
            r = run("msiextract", "-C", tmp, path)
            if r.returncode:
                errors.append({"where": where, "error": "msiextract: " + r.stderr.decode()[-200:]})
            note("msi")
            walk_dir(tmp, where, depth)
            t2 = tempfile.mkdtemp(prefix="pscan-", dir=None)
            run("7zz", "x", "-y", "-o" + t2, path)           # the MSI's own streams and cabinets
            walk_dir(t2, where + " (streams)", depth + 2)
            shutil.rmtree(t2, ignore_errors=True)
        elif low.endswith("-setup.exe") and depth == 0:
            tmp = tempfile.mkdtemp(prefix="pscan-", dir=None)
            r = run("7zz", "x", "-y", "-onsis", "-o" + tmp, path) if False else run("7zz", "x", "-y", "-o" + tmp, path)
            note("nsis")
            stats["containers"]["nsis_files"] = sum(len(f) for _, _, f in os.walk(tmp))
            if stats["containers"]["nsis_files"] < 5:
                errors.append({"where": where, "error": "7zz extracted too little from the NSIS installer"})
            walk_dir(tmp, where, depth)
        elif pyinstaller(data, where):
            pass
        else:
            visit_bytes(data, where, depth)
    except Exception as e:  # noqa: BLE001
        errors.append({"where": where, "error": repr(e)})
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def planted_control():
    """Every term, planted in a zip member (UTF-8 and UTF-16LE), must be found by the scan's own walk; otherwise the scan could say clean about anything. Returns the terms missed."""
    global hits, other
    saved = (len(hits), dict(stats), dict(other))
    tmp = tempfile.mkdtemp(prefix="pscan-control-")
    try:
        zp = os.path.join(tmp, "control.zip")
        with zipfile.ZipFile(zp, "w") as z:
            for i, word in enumerate([ACCOUNT, "/Users/" + ACCOUNT] + EXTRA):
                z.writestr(f"m{i}.txt", b"prefix " + word.encode() + b" suffix")
                z.writestr(f"w{i}.txt", ("prefix " + word + " suffix").encode("utf-16-le"))
        visit_file(zp, "control.zip", 0)
        found = {h["pattern"] for h in hits[saved[0]:]}
        del hits[saved[0]:]
        stats.clear(); stats.update(saved[1]); other.clear(); other.update(saved[2])
        return [w for w in [ACCOUNT, "/Users/" + ACCOUNT] + EXTRA if w not in found or (w + " (utf-16)") not in found]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


control_missed = planted_control()
if control_missed:
    sys.exit("privacy_scan: the scan did not find terms planted in its own control zip: " + ", ".join(w[:2] + "..." for w in control_missed))
per_file = {}
for f in FILES:
    before = len(hits)
    visit_file(f, os.path.basename(f), 0)
    per_file[os.path.basename(f)] = len(hits) - before
    print("%-52s hits=%d" % (os.path.basename(f), len(hits) - before), flush=True)
# the retention check's format (gate_retention.py, kind "privacy"): files scanned, every finding, and every installer that could not be opened
installers_not_opened = sorted(n for n in per_file if any(str(e.get("where", "")).startswith(n) for e in errors))
json.dump({"schema": "redevops.privacy-scan/1", "files": len(per_file), "members": stats["scanned"], "terms": len(EXTRA) + 3, "control_planted_terms_found": True,
           "findings": hits + cred_hits, "installers_not_opened": installers_not_opened,
           "exact_pins_applied": pins_applied, "pins_review_by": REL.PINS_REVIEW_BY if PINS_CURRENT else "expired: no pin applied",
           "per_file": per_file, "hits": hits, "credential_shapes": cred_hits, "other_users_paths": other, "errors": errors, "stats": stats}, open(OUT, "w"), indent=1)
print("members scanned: %d, bytes: %.1f GB, containers: %s" % (stats["scanned"], stats["bytes"] / 1e9, stats["containers"]))
print("credential-shape records:", len(cred_hits), sorted({c["kind"] for c in cred_hits}))
print("hit records:", len(hits), "| errors:", len(errors), "| /Users/<name> owners seen:", {k: v["count"] for k, v in other.items()})
sys.exit(1 if hits or errors or cred_hits else 0)
