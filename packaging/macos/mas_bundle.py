#!/usr/bin/env python3
"""Store metadata, signing plan and checks of the Mac App Store (.mas) bundle. Standard library only.

  python3 -I packaging/macos/mas_bundle.py info <App.app> --additions <plist> --build-number <N> --bundle-id <id>
      merge the Store keys into Contents/Info.plist and set CFBundleVersion (the build number)
  python3 -I packaging/macos/mas_bundle.py entitlements --template <plist> --out <plist> [--profile <p> --bundle-id <id>]
      render the entitlements a role is signed with; with a provisioning profile (real signing) add the application and team
      identifiers it grants, after checking it is a Mac App Store profile for this bundle identifier
  python3 -I packaging/macos/mas_bundle.py profile <embedded.provisionprofile> --bundle-id <id>
      check a provisioning profile and print its non-secret summary (name, team, application identifier, expiry)
  python3 -I packaging/macos/mas_bundle.py sign-plan <App.app> --bundle-id <id>
      the inside-out signing list (packaging/macos/macho_sign_order.py) with the explicit identifier of every file:
      "<role> <identifier> <path>" lines
  python3 -I packaging/macos/mas_bundle.py digest <App.app>
      sha256 over the bundle tree (paths, file contents, symlink targets): identifies the unsigned assembled app
  python3 -I packaging/macos/mas_bundle.py helper-plist --bundle-id <id> --out <plist>
      the MCP helper's own Info.plist (CFBundleIdentifier <id>.rails-mcp), which deploy/mcp-helper/build.rs embeds
  python3 -I packaging/macos/mas_bundle.py check <App.app> --bundle-id <id> [--additions <plist>] [--signed
      --app-entitlements <plist> --sidecar-entitlements <plist> --helper-entitlements <plist>] [--mode adhoc|real] [--json <out>]
      the static checks (every Mach-O signed, placed in MacOS/Frameworks, arm64, minimum OS; Info.plist Store keys; no ATS
      loosening; privacy manifest; icon; no docker strings in the launcher; Store exclusions absent from the sidecar; the MCP
      helper present, with its own embedded Info.plist) and, with --signed, the codesign read-backs (verify --strict --deep, identifiers, entitlements per role, the
      helper in its own sandbox with network client only, never inherit) and no file carrying the
      com.apple.quarantine extended attribute (App Store Connect refuses such a package, error 91109). Exit 1 on any failure.

Nothing here signs, reads a keychain or needs a secret. A provisioning profile carries no secret (it is embedded in the app).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import macho_sign_order  # noqa: E402

LC_CODE_SIGNATURE = 0x1D
LC_VERSION_MIN_MACOSX = 0x24
LC_BUILD_VERSION = 0x32
CPU_NAMES = {0x0100000C: "arm64", 0x01000007: "x86_64", 0x0000000C: "arm", 0x00000007: "i386"}
SIDECAR_NAME = "redevops-sidecar"
#: the MCP helper MCP clients start (deploy/mcp-helper): its own sandbox, never inherit (packaging/stores/macos-mas/mcp-helper.entitlements.plist)
HELPER_NAME = "rails-mcp"
HELPER_REQUIRED = {"com.apple.security.app-sandbox": True, "com.apple.security.network.client": True}
#: modules the Store build leaves out of the sidecar (packaging/redevops-sidecar.spec, MAS_EXCLUDED)
MAS_EXCLUDED = ("agentic_os.mission.pair_real", "agentic_os.integrations.libreoffice_app", "agentic_os.control_plane", "agentic_os.views")
#: present in every sidecar archive: proves the name search can see the archive's module table at all
SIDECAR_POSITIVE_CONTROL = "agentic_os.projects_api"
MAS_RUNTIME_HOOK = "pyi_rth_mas_distribution"
PRIVACY_KEYS = ("NSPrivacyTracking", "NSPrivacyTrackingDomains", "NSPrivacyCollectedDataTypes", "NSPrivacyAccessedAPITypes")
ATS_LOOSENING = ("NSAllowsArbitraryLoads", "NSAllowsArbitraryLoadsInWebContent", "NSAllowsArbitraryLoadsForMedia")
QUARANTINE_XATTR = "com.apple.quarantine"
VERSION_RE = re.compile(r"^\d+(\.\d+){0,2}$")
REASON_RE = re.compile(r"^[0-9A-F]{4}\.\d$")


# ---- Mach-O ---------------------------------------------------------------------------------------------------------------
def _slices(data: bytes) -> list[tuple[int, bytes]]:
    """(cputype, thin image) for every architecture of a thin or universal Mach-O."""
    magic = data[:4]
    if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        wide = magic == b"\xca\xfe\xba\xbf"
        n = int.from_bytes(data[4:8], "big")
        out, off, step = [], 8, (32 if wide else 20)
        for _ in range(n):
            ent = data[off:off + step]
            cpu = int.from_bytes(ent[0:4], "big")
            if wide:
                o, s = int.from_bytes(ent[8:16], "big"), int.from_bytes(ent[16:24], "big")
            else:
                o, s = int.from_bytes(ent[8:12], "big"), int.from_bytes(ent[12:16], "big")
            out.append((cpu, data[o:o + s]))
            off += step
        return out
    return [(int.from_bytes(data[4:8], "little"), data)]


def _version(v: int) -> str:
    return f"{v >> 16}.{(v >> 8) & 0xFF}.{v & 0xFF}"


def macho_info(path: Path) -> dict:
    """Architectures, code-signature presence and minimum macOS of every slice of a Mach-O file."""
    data = path.read_bytes()
    slices = []
    for cpu, img in _slices(data):
        if img[:4] not in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe"):
            slices.append({"arch": CPU_NAMES.get(cpu, hex(cpu)), "parsed": False})
            continue
        hdr = 32 if img[:4] == b"\xcf\xfa\xed\xfe" else 28
        ncmds = int.from_bytes(img[16:20], "little")
        off, signed, minos, sdk = hdr, False, None, None
        for _ in range(ncmds):
            cmd = int.from_bytes(img[off:off + 4], "little")
            size = int.from_bytes(img[off + 4:off + 8], "little")
            if size <= 0:
                break
            if cmd == LC_CODE_SIGNATURE:
                signed = True
            elif cmd == LC_BUILD_VERSION:
                minos = _version(int.from_bytes(img[off + 12:off + 16], "little"))
                sdk = _version(int.from_bytes(img[off + 16:off + 20], "little"))
            elif cmd == LC_VERSION_MIN_MACOSX:
                minos = _version(int.from_bytes(img[off + 8:off + 12], "little"))
                sdk = _version(int.from_bytes(img[off + 12:off + 16], "little"))
            off += size
        slices.append({"arch": CPU_NAMES.get(cpu, hex(cpu)), "parsed": True, "signed": signed, "minos": minos, "sdk": sdk})
    return {"slices": slices}


LC_SEGMENT_64 = 0x19
#: the helper's embedded Info.plist: macOS sets up the sandbox of a command-line tool started by another app only when the tool
#: carries a CFBundleIdentifier in __TEXT,__info_plist. Padded to a fixed size so a scratch copy can name another identifier.
HELPER_PLIST_SIZE = 1024


def helper_info_plist(bundle_id: str) -> bytes:
    """The helper's Info.plist (deploy/mcp-helper/build.rs embeds it), its identifier the helper's signing identifier, padded."""
    body = plistlib.dumps({"CFBundleIdentifier": f"{bundle_id}.{HELPER_NAME}", "CFBundleName": HELPER_NAME,
                           "CFBundleInfoDictionaryVersion": "6.0"}, fmt=plistlib.FMT_XML)
    if len(body) > HELPER_PLIST_SIZE:
        raise SystemExit(f"the helper Info.plist for {bundle_id!r} is longer than {HELPER_PLIST_SIZE} bytes")
    return body + b"\n" * (HELPER_PLIST_SIZE - len(body))       # whitespace after </plist> is still the same plist


def _info_plist_section(img: bytes) -> tuple[int, int] | None:
    """(file offset, size) of __TEXT,__info_plist in a thin 64-bit Mach-O image, or None."""
    if img[:4] != b"\xcf\xfa\xed\xfe":
        return None
    ncmds, off = int.from_bytes(img[16:20], "little"), 32
    for _ in range(ncmds):
        cmd, size = int.from_bytes(img[off:off + 4], "little"), int.from_bytes(img[off + 4:off + 8], "little")
        if size <= 0:
            break
        if cmd == LC_SEGMENT_64 and img[off + 8:off + 24].rstrip(b"\0") == b"__TEXT":
            nsects = int.from_bytes(img[off + 64:off + 68], "little")
            for i in range(nsects):
                s = off + 72 + 80 * i
                if img[s:s + 16].rstrip(b"\0") == b"__info_plist":
                    return int.from_bytes(img[s + 48:s + 52], "little"), int.from_bytes(img[s + 40:s + 48], "little")
        off += size
    return None


def read_helper_plist(path: Path) -> dict | None:
    """The Info.plist embedded in a thin arm64 helper, or None when there is none (or it does not parse)."""
    data = path.read_bytes()
    sect = _info_plist_section(data)
    if sect is None:
        return None
    o, n = sect
    try:
        return plistlib.loads(data[o:o + n].rstrip(b"\0\n\t "))
    except (plistlib.InvalidFileException, ValueError):
        return None


def set_helper_bundle_id(path: Path, bundle_id: str) -> None:
    """Rewrite, in place, the embedded Info.plist of an UNSIGNED helper for another app bundle id (a scratch copy under its own id
    is signed afterwards). The section keeps its size; refuses a helper without one or a plist that would not fit."""
    data = bytearray(path.read_bytes())
    sect = _info_plist_section(bytes(data))
    if sect is None:
        raise SystemExit(f"{path} has no __TEXT,__info_plist section (build it with build-mas.sh)")
    o, n = sect
    body = helper_info_plist(bundle_id).rstrip(b"\n")
    if len(body) > n:
        raise SystemExit(f"{path}: the Info.plist for {bundle_id!r} does not fit its {n}-byte section")
    data[o:o + n] = body + b"\n" * (n - len(body))
    path.write_bytes(bytes(data))


def _vtuple(v: str) -> tuple[int, ...]:
    t = tuple(int(x) for x in v.split("."))
    return t + (0,) * (3 - len(t))


# ---- Info.plist, entitlements, profile -------------------------------------------------------------------------------------
def merge_info(app: Path, additions: Path, build_number: str, bundle_id: str) -> dict:
    if not VERSION_RE.match(build_number):
        raise SystemExit(f"build number {build_number!r} is not 1 to 3 dot-separated integers")
    info_p = app / "Contents" / "Info.plist"
    info = plistlib.loads(info_p.read_bytes())
    if info.get("CFBundleIdentifier") != bundle_id:
        raise SystemExit(f"{info_p}: CFBundleIdentifier is {info.get('CFBundleIdentifier')!r}, expected {bundle_id!r}")
    add = plistlib.loads(additions.read_bytes())
    if "CFBundleVersion" in add:
        raise SystemExit(f"{additions}: CFBundleVersion is the build number, given per build, not in the additions")
    changed = {k: {"from": info.get(k), "to": v} for k, v in add.items() if info.get(k) != v}
    info.update(add)
    if info.get("CFBundleVersion") != build_number:
        changed["CFBundleVersion"] = {"from": info.get("CFBundleVersion"), "to": build_number}
    info["CFBundleVersion"] = build_number
    info_p.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_XML, sort_keys=True))
    return changed


def read_profile(path: Path) -> dict:
    """The property list inside a provisioning profile (a CMS-signed XML plist), without the security CLI or a keychain."""
    raw = path.read_bytes()
    start, end = raw.find(b"<?xml"), raw.find(b"</plist>")
    if start < 0 or end < 0:
        raise SystemExit(f"{path}: no property list found (not a provisioning profile?)")
    return plistlib.loads(raw[start:end + len(b"</plist>")])


def check_profile(prof: dict, bundle_id: str, now: _dt.datetime | None = None) -> dict:
    """A Mac App Store distribution profile for exactly this bundle identifier, not expired. Returns its summary."""
    ent = prof.get("Entitlements") or {}
    teams = prof.get("TeamIdentifier") or []
    if len(teams) != 1:
        raise SystemExit(f"profile names {len(teams)} teams, expected one")
    team = teams[0]
    app_id = ent.get("com.apple.application-identifier") or ent.get("application-identifier")
    problems = []
    if app_id != f"{team}.{bundle_id}":
        problems.append(f"application identifier is {app_id!r}, expected {team}.{bundle_id!r}")
    if ent.get("com.apple.developer.team-identifier", team) != team:
        problems.append("the team identifier entitlement differs from the profile's team")
    if "OSX" not in (prof.get("Platform") or []):
        problems.append(f"platform is {prof.get('Platform')!r}, not macOS (OSX)")
    if prof.get("ProvisionedDevices") or prof.get("ProvisionsAllDevices"):
        problems.append("it lists devices (a development or Developer ID profile), not a Mac App Store profile")
    exp = prof.get("ExpirationDate")
    now = now or _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
    if isinstance(exp, _dt.datetime) and exp.replace(tzinfo=None) <= now:
        problems.append(f"expired on {exp:%Y-%m-%d}")
    if problems:
        raise SystemExit("provisioning profile refused: " + "; ".join(problems))
    return {"name": prof.get("Name"), "team": team, "application_identifier": app_id,
            "expires": exp.strftime("%Y-%m-%d") if isinstance(exp, _dt.datetime) else None, "uuid": prof.get("UUID")}


def render_entitlements(template: Path, profile: Path | None, bundle_id: str | None) -> dict:
    ent = plistlib.loads(template.read_bytes())
    if profile is not None:
        if not bundle_id:
            raise SystemExit("--bundle-id is needed with --profile")
        summary = check_profile(read_profile(profile), bundle_id)
        ent["com.apple.application-identifier"] = summary["application_identifier"]
        ent["com.apple.developer.team-identifier"] = summary["team"]
    return ent


# ---- signing plan, digest -------------------------------------------------------------------------------------------------
def identifier_for(bundle_id: str, role: str, rel: str) -> str:
    """Explicit codesign identifiers: the bundle id for the main executable, <id>.sidecar for the nested sidecar, and
    <id>.<path below Contents, dotted> for every other file (codesign would otherwise derive one from the file name)."""
    if role == "main":
        return bundle_id
    name = Path(rel).name
    if role == "executable" and name == SIDECAR_NAME:
        return f"{bundle_id}.sidecar"
    if role == "helper":
        return f"{bundle_id}.{name}"            # its sandbox container is named after this identifier
    below = rel.split("Contents/", 1)[-1]
    return bundle_id + "." + re.sub(r"[^A-Za-z0-9.-]", "-", below.replace("/", "."))


def sign_plan(app: Path, bundle_id: str) -> list[dict]:
    plan = [dict(e, identifier=identifier_for(bundle_id, e["role"], e["path"])) for e in macho_sign_order.sign_order(app)]
    mains = [e for e in plan if e["role"] == "main"]
    if len(mains) != 1:
        raise SystemExit(f"{app}: expected exactly one main executable, found {len(mains)}")
    ids = [e["identifier"] for e in plan]
    if len(ids) != len(set(ids)):
        raise SystemExit("two files would get the same signing identifier")
    return plan


def tree_digest(app: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(app.rglob("*"), key=lambda q: q.relative_to(app).as_posix()):
        rel = p.relative_to(app).as_posix()
        if p.is_symlink():
            h.update(f"L\0{rel}\0{os.readlink(p)}\n".encode())
        elif p.is_file():
            h.update(f"F\0{rel}\0{hashlib.sha256(p.read_bytes()).hexdigest()}\0{os.access(p, os.X_OK)}\n".encode())
        elif p.is_dir():
            h.update(f"D\0{rel}\n".encode())
    return h.hexdigest()


# ---- checks ---------------------------------------------------------------------------------------------------------------
def _icns_types(path: Path) -> list[str]:
    raw = path.read_bytes()
    if raw[:4] != b"icns":
        return []
    out, off = [], 8
    while off + 8 <= len(raw):
        t, n = raw[off:off + 4], int.from_bytes(raw[off + 4:off + 8], "big")
        if n < 8:
            break
        out.append(t.decode("latin-1"))
        off += n
    return out


def _codesign(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["/usr/bin/codesign", *args], capture_output=True, text=False)


def _entitlements_of(path: Path) -> dict:
    r = _codesign(["-d", "--entitlements", ":-", str(path)])
    body = r.stdout.strip()
    return plistlib.loads(body) if body else {}


def _identifier_of(path: Path) -> str | None:
    r = _codesign(["-d", "-v", str(path)])
    m = re.search(rb"^Identifier=(.+)$", r.stderr + r.stdout, re.M)
    return m.group(1).decode() if m else None


def quarantined(app: Path) -> list[str]:
    """Paths below the app ("." is the app itself) of the files, folders and symbolic links that carry com.apple.quarantine.
    One BSD find run (macOS): -xattrname reads the attribute of a symbolic link itself. Raises OSError if find cannot test it."""
    r = subprocess.run(["/usr/bin/find", str(app), "-xattrname", QUARANTINE_XATTR], capture_output=True, text=False)
    if r.returncode != 0:
        raise OSError(f"find -xattrname failed: {r.stderr.decode(errors='replace').strip()}")
    return sorted(os.path.relpath(os.fsdecode(x), app) for x in r.stdout.splitlines() if x)


def check(app: Path, bundle_id: str, additions: Path | None = None, signed: bool = False, app_ent: Path | None = None,
          sidecar_ent: Path | None = None, mode: str = "adhoc", helper_ent: Path | None = None) -> dict:
    results: list[dict] = []

    def rec(cid: str, ok: bool, detail) -> None:
        results.append({"check": cid, "ok": bool(ok), "detail": detail})

    c = app / "Contents"
    info = plistlib.loads((c / "Info.plist").read_bytes())
    rec("info.bundle_id", info.get("CFBundleIdentifier") == bundle_id, info.get("CFBundleIdentifier"))
    sv, bv = str(info.get("CFBundleShortVersionString", "")), str(info.get("CFBundleVersion", ""))
    rec("info.versions", bool(VERSION_RE.match(sv) and VERSION_RE.match(bv)), {"CFBundleShortVersionString": sv, "CFBundleVersion": bv})
    enc = info.get("ITSAppUsesNonExemptEncryption")
    rec("info.encryption_exempt", enc is False, enc)
    if additions is not None:
        add = plistlib.loads(additions.read_bytes())
        diff = {k: info.get(k) for k, v in add.items() if info.get(k) != v}
        rec("info.store_keys", not diff, diff or sorted(add))
    ats = info.get("NSAppTransportSecurity") or {}
    loose = sorted(k for k in ATS_LOOSENING if ats.get(k) is True) + (["NSExceptionDomains"] if ats.get("NSExceptionDomains") else [])
    rec("info.no_ats_loosening", not loose, loose or "no NSAppTransportSecurity exception")
    rec("info.category", str(info.get("LSApplicationCategoryType", "")).startswith("public.app-category."), info.get("LSApplicationCategoryType"))
    minimum = str(info.get("LSMinimumSystemVersion", ""))

    pi = c / "Resources" / "PrivacyInfo.xcprivacy"
    try:
        priv = plistlib.loads(pi.read_bytes())
        reasons = {e.get("NSPrivacyAccessedAPIType"): e.get("NSPrivacyAccessedAPITypeReasons") for e in priv.get("NSPrivacyAccessedAPITypes", [])}
        ok = (all(k in priv for k in PRIVACY_KEYS) and priv["NSPrivacyTracking"] is False and priv["NSPrivacyTrackingDomains"] == []
              and all(r and all(REASON_RE.match(x) for x in r) for r in reasons.values()))
        rec("privacy_manifest", ok, {"tracking": priv.get("NSPrivacyTracking"), "collected": len(priv.get("NSPrivacyCollectedDataTypes", [])),
                                     "api_reasons": reasons})
    except (OSError, plistlib.InvalidFileException, AttributeError, TypeError) as e:
        rec("privacy_manifest", False, f"{pi.relative_to(app)}: {e}")

    icon = info.get("CFBundleIconFile")
    if icon:
        ip = c / "Resources" / (icon if icon.endswith(".icns") else icon + ".icns")
        types = _icns_types(ip) if ip.is_file() else []
        rec("icon_1024", "ic10" in types, types or f"{ip.name} missing or not an icns")
    else:
        rec("icon_1024", False, "no CFBundleIconFile")

    machos = [p for p in sorted(c.rglob("*")) if p.is_file() and not p.is_symlink() and macho_sign_order.is_macho(p)]
    infos = {p.relative_to(app).as_posix(): macho_info(p) for p in machos}
    unsigned = [r for r, i in infos.items() if not all(s.get("signed") for s in i["slices"])]
    rec("macho.all_signed", bool(machos) and not unsigned, unsigned or f"{len(machos)} Mach-O files, each slice has a code signature")
    misplaced = [r for r in infos if not r.startswith(("Contents/MacOS/", "Contents/Frameworks/"))]
    rec("macho.placement", not misplaced, misplaced or "only in Contents/MacOS and Contents/Frameworks")
    no_arm = [r for r, i in infos.items() if "arm64" not in {s["arch"] for s in i["slices"]}]
    archs = sorted({s["arch"] for i in infos.values() for s in i["slices"]})
    rec("macho.arm64", not no_arm, no_arm or {"architectures": archs})
    if archs == ["arm64"]:
        rec("info.minimum_for_arm64_only", bool(minimum) and _vtuple(minimum) >= (12, 0, 0), minimum or "LSMinimumSystemVersion missing")
    too_new = {r: s["minos"] for r, i in infos.items() for s in i["slices"] if s.get("minos") and minimum and _vtuple(s["minos"]) > _vtuple(minimum)}
    rec("macho.minos_within_minimum", not too_new, too_new or {"LSMinimumSystemVersion": minimum,
                                                                 "max_minos": max((s["minos"] for i in infos.values() for s in i["slices"] if s.get("minos")),
                                                                                  key=_vtuple, default=None)})
    main = c / "MacOS" / str(info.get("CFBundleExecutable", ""))
    if main.is_file():
        rec("launcher.no_docker", b"docker" not in main.read_bytes().lower(), "no 'docker' bytes in the main executable")
    else:
        rec("launcher.no_docker", False, f"{main.name} missing")
    sidecar = c / "MacOS" / SIDECAR_NAME
    if sidecar.is_file():
        blob = sidecar.read_bytes()
        seen = SIDECAR_POSITIVE_CONTROL.encode() in blob
        present = [m for m in MAS_EXCLUDED if m.encode() in blob]
        hook = MAS_RUNTIME_HOOK.encode() in blob
        rec("sidecar.store_exclusions", seen and not present and hook,
            {"module_table_visible": seen, "excluded_modules_present": present, "store_runtime_hook": hook})
    else:
        rec("sidecar.store_exclusions", False, f"{SIDECAR_NAME} missing")
    helper = c / "MacOS" / HELPER_NAME
    if helper.is_file() and not helper.is_symlink() and macho_sign_order.is_macho(helper):
        rec("helper.mcp", macho_sign_order.filetype(helper) == macho_sign_order.MH_EXECUTE,
            f"{HELPER_NAME}: the MCP helper clients start (Agents, Connect)")
        # without its own CFBundleIdentifier macOS stops the helper at launch (it cannot set up a sandbox for it)
        hp = read_helper_plist(helper) or {}
        want_id = f"{bundle_id}.{HELPER_NAME}"
        rec("helper.info_plist", hp.get("CFBundleIdentifier") == want_id,
            {"CFBundleIdentifier": hp.get("CFBundleIdentifier"), "expected": want_id} if hp else "no embedded __TEXT,__info_plist")
    else:
        rec("helper.mcp", False, f"Contents/MacOS/{HELPER_NAME} missing: Agents, Connect hands clients its path (build-mas.sh builds it)")
        rec("helper.info_plist", False, f"Contents/MacOS/{HELPER_NAME} missing")
    prof = c / "embedded.provisionprofile"
    if mode == "real":
        try:
            rec("provisioning_profile", True, check_profile(read_profile(prof), bundle_id))
        except (OSError, SystemExit) as e:
            rec("provisioning_profile", False, str(e))

    if signed:
        r = _codesign(["--verify", "--strict", "--deep", "--verbose=2", str(app)])
        rec("codesign.verify_strict_deep", r.returncode == 0, (r.stderr or r.stdout).decode(errors="replace").strip().splitlines()[-2:])
        plan = sign_plan(app, bundle_id)
        want_app = plistlib.loads(app_ent.read_bytes()) if app_ent else None
        want_side = plistlib.loads(sidecar_ent.read_bytes()) if sidecar_ent else None
        want_helper = plistlib.loads(helper_ent.read_bytes()) if helper_ent else None
        bad_ids, bad_ent, helper_seen = {}, {}, {}
        for e in plan:
            p = app / e["path"]
            got_id = _identifier_of(p)
            if got_id != e["identifier"]:
                bad_ids[e["path"]] = got_id
            got = _entitlements_of(p)
            want = {"library": {}, "executable": want_side, "helper": want_helper, "main": want_app}[e["role"]]
            if want is not None and got != want:
                bad_ent[e["path"]] = sorted(got)
            if e["role"] == "helper":
                helper_seen[e["path"]] = got
        rec("codesign.identifiers", not bad_ids, bad_ids or f"{len(plan)} files carry their planned identifier")
        rec("codesign.entitlements_per_role", not bad_ent,
            bad_ent or {"main": sorted(want_app or {}), "sidecar": sorted(want_side or {}), "helper": sorted(want_helper or {}),
                        "libraries": "none"})
        # the helper is started by other applications: its own sandbox (never inherit, which would stop it), network client, nothing else
        bad_helper = {k: sorted(v) for k, v in helper_seen.items() if v != HELPER_REQUIRED}
        rec("codesign.helper_own_sandbox", bool(helper_seen) and not bad_helper,
            bad_helper or (sorted(HELPER_REQUIRED) if helper_seen else "no helper was signed"))
        try:
            q = quarantined(app)
            rec("xattr.no_quarantine", not q, q or f"no file carries {QUARANTINE_XATTR}")
        except OSError as e:
            rec("xattr.no_quarantine", False, str(e))
    return {"app": str(app), "mode": mode, "signed": signed, "ok": all(r["ok"] for r in results), "checks": results,
            "macho": infos}


# ---- CLI ------------------------------------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("info"); a.add_argument("app"); a.add_argument("--additions", required=True)
    a.add_argument("--build-number", required=True); a.add_argument("--bundle-id", required=True)
    a = sub.add_parser("entitlements"); a.add_argument("--template", required=True); a.add_argument("--out", required=True)
    a.add_argument("--profile"); a.add_argument("--bundle-id")
    a = sub.add_parser("profile"); a.add_argument("profile"); a.add_argument("--bundle-id", required=True)
    a = sub.add_parser("sign-plan"); a.add_argument("app"); a.add_argument("--bundle-id", required=True)
    a = sub.add_parser("digest"); a.add_argument("app")
    a = sub.add_parser("helper-plist"); a.add_argument("--bundle-id", required=True); a.add_argument("--out", required=True)
    a = sub.add_parser("check"); a.add_argument("app"); a.add_argument("--bundle-id", required=True); a.add_argument("--additions")
    a.add_argument("--signed", action="store_true"); a.add_argument("--app-entitlements"); a.add_argument("--sidecar-entitlements")
    a.add_argument("--helper-entitlements")
    a.add_argument("--mode", choices=("adhoc", "real"), default="adhoc"); a.add_argument("--json")
    a = ap.parse_args(argv)
    if a.cmd == "info":
        print(json.dumps(merge_info(Path(a.app), Path(a.additions), a.build_number, a.bundle_id), indent=1, default=str))
    elif a.cmd == "entitlements":
        ent = render_entitlements(Path(a.template), Path(a.profile) if a.profile else None, a.bundle_id)
        Path(a.out).write_bytes(plistlib.dumps(ent, fmt=plistlib.FMT_XML, sort_keys=True))
        print(" ".join(sorted(ent)))
    elif a.cmd == "profile":
        print(json.dumps(check_profile(read_profile(Path(a.profile)), a.bundle_id), indent=1))
    elif a.cmd == "sign-plan":
        for e in sign_plan(Path(a.app), a.bundle_id):
            print(f"{e['role']} {e['identifier']} {e['path']}")
    elif a.cmd == "digest":
        print(tree_digest(Path(a.app)))
    elif a.cmd == "helper-plist":
        Path(a.out).write_bytes(helper_info_plist(a.bundle_id))
        print(f"{a.bundle_id}.{HELPER_NAME}")
    elif a.cmd == "check":
        rep = check(Path(a.app), a.bundle_id, Path(a.additions) if a.additions else None, a.signed,
                    Path(a.app_entitlements) if a.app_entitlements else None,
                    Path(a.sidecar_entitlements) if a.sidecar_entitlements else None, a.mode,
                    Path(a.helper_entitlements) if a.helper_entitlements else None)
        if a.json:
            Path(a.json).write_text(json.dumps(rep, indent=1, default=str) + "\n")
        for r in rep["checks"]:
            print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['check']:<34} {json.dumps(r['detail'], default=str)[:220]}")
        print("ALL CHECKS PASSED" if rep["ok"] else "CHECKS FAILED")
        return 0 if rep["ok"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
