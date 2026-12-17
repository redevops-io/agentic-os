"""The Mac App Store (.mas) build: Store metadata, the sidecar's Store flavour, the signing plan and the checks (milestone M4).

1. Store files (packaging/stores/macos-mas): the exact entitlements per role, the Info.plist keys, the privacy manifest, and
   their agreement with the launcher overlay tauri.mas.conf.json.
2. Spec: SIDECAR_FLAVOUR=mas leaves the installers, the LibreOffice driver and the control-plane pages out and adds the Store
   runtime hook; unset keeps exactly the default Analysis; mas needs onedir.
3. packaging/macos/mas_bundle.py: Mach-O parsing, the signing plan and its identifiers, Info.plist merge, provisioning-profile
   checks, the tree digest, and every static check on a synthetic bundle (each failure mode turns its check red).
4. The shell scripts: inside-out without --deep, no keychain tool, ad-hoc mode refuses real identities, the owner script passes
   the API key by path only.
5. macOS with a C compiler: sign-mas.sh signs a small real bundle ad hoc end to end (codesign + unsigned productbuild) and its
   read-back checks pass.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PK = ROOT / "packaging"
MACOS = PK / "macos"
STORE = PK / "stores" / "macos-mas"
SRC_TAURI = ROOT / "deploy" / "launcher" / "src-tauri"
sys.path.insert(0, str(MACOS))

import mas_bundle  # noqa: E402

BUNDLE_ID = "io.redevops.agentic-apps.r0prime.mas"
DARWIN_CC = pytest.mark.skipif(sys.platform != "darwin" or shutil.which("cc") is None or not Path("/usr/bin/codesign").exists(),
                               reason="needs macOS, cc and codesign")


def _plist(p: Path) -> dict:
    return plistlib.loads(p.read_bytes())


# ---- 1. Store files -----------------------------------------------------------------------------------------------------
def test_app_entitlements_are_exactly_the_store_set():
    assert _plist(STORE / "app.entitlements.plist") == {
        "com.apple.security.app-sandbox": True,
        "com.apple.security.network.client": True,
        "com.apple.security.network.server": True,
        "com.apple.security.files.user-selected.read-only": True,       # M2B: read-only suffices (MAC_APP_STORE.md 12)
        "com.apple.security.files.bookmarks.app-scope": True,
    }


def test_sidecar_entitlements_are_sandbox_and_inherit_only():
    assert _plist(STORE / "sidecar.entitlements.plist") == {"com.apple.security.app-sandbox": True, "com.apple.security.inherit": True}


def test_the_mcp_helper_has_its_own_sandbox_with_network_client_only_and_never_inherit():
    # started by another application (an MCP client), which has no sandbox of this app to inherit
    ent = _plist(STORE / "mcp-helper.entitlements.plist")
    assert ent == {"com.apple.security.app-sandbox": True, "com.apple.security.network.client": True} == mas_bundle.HELPER_REQUIRED
    assert "com.apple.security.inherit" not in ent


def test_no_draft_and_no_developer_id_entitlement_remains():
    assert not list(STORE.glob("*DRAFT*"))
    for f in STORE.glob("*.plist"):
        text = f.read_text(encoding="utf-8")
        assert "<key>com.apple.security.cs." not in text and "temporary-exception" not in text.split("Deliberately absent")[0]


def test_info_additions_carry_the_owner_decisions():
    add = _plist(STORE / "Info.plist.additions.plist")
    assert add == {
        "CFBundleShortVersionString": "1.0",
        "LSApplicationCategoryType": "public.app-category.business",
        "LSMinimumSystemVersion": "12.0",
        "ITSAppUsesNonExemptEncryption": False,
        "NSHumanReadableCopyright": json.loads((SRC_TAURI / "tauri.conf.json").read_text())["bundle"]["copyright"],
        "NSLocalNetworkUsageDescription": "rAIls Apps checks whether the business apps you connect on your local network are running.",
        "CFBundleDocumentTypes": [{"CFBundleTypeName": "Folder", "CFBundleTypeRole": "Viewer", "LSHandlerRank": "None",
                                   "LSItemContentTypes": ["public.folder"]}],
    }
    assert "NSAppTransportSecurity" not in add and "CFBundleVersion" not in add


def test_privacy_manifest_declares_no_tracking_no_collection_and_the_audited_reasons():
    p = _plist(STORE / "PrivacyInfo.xcprivacy")
    assert p["NSPrivacyTracking"] is False and p["NSPrivacyTrackingDomains"] == [] and p["NSPrivacyCollectedDataTypes"] == []
    reasons = {e["NSPrivacyAccessedAPIType"]: e["NSPrivacyAccessedAPITypeReasons"] for e in p["NSPrivacyAccessedAPITypes"]}
    assert reasons == {"NSPrivacyAccessedAPICategoryFileTimestamp": ["C617.1", "3B52.1"],
                       "NSPrivacyAccessedAPICategorySystemBootTime": ["35F9.1"],
                       "NSPrivacyAccessedAPICategoryDiskSpace": ["E174.1"]}


def test_the_launcher_overlay_agrees_with_the_store_keys():
    overlay = json.loads((SRC_TAURI / "tauri.mas.conf.json").read_text())
    add = _plist(STORE / "Info.plist.additions.plist")
    assert overlay["identifier"] == BUNDLE_ID
    assert overlay["bundle"]["macOS"]["minimumSystemVersion"] == add["LSMinimumSystemVersion"]
    assert overlay["bundle"]["category"] == "Business"
    assert overlay["productName"] == "rAIls Apps"
    assert "app" not in overlay


def test_the_store_files_are_used_by_the_mas_scripts_only():
    users = [p.relative_to(ROOT).as_posix() for p in (PK).rglob("*.sh") if "stores/macos-mas" in p.read_text(errors="ignore")]
    assert sorted(users) == ["packaging/macos/build-mas.sh", "packaging/macos/sign-mas.sh"]
    tauri = (SRC_TAURI / "tauri.conf.json").read_text()
    assert "macos-mas" not in tauri and "PrivacyInfo" not in tauri


# ---- 2. spec ------------------------------------------------------------------------------------------------------------
def _exec_spec(monkeypatch, flavour: str | None, layout: str | None = "onedir") -> dict:
    seen: dict = {}

    class Analysis:
        def __init__(self, scripts, **kw):
            seen["analysis"] = kw
            self.pure, self.scripts, self.binaries, self.datas = [], [], [], []

    stub = types.ModuleType("PyInstaller.utils.hooks")
    stub.collect_submodules = lambda name: [name] + ([f"{name}.mission.pair_real", f"{name}.views", f"{name}.projects_api"]
                                                     if name == "agentic_os" else [])
    stub.collect_data_files = lambda name: []
    for k, v in {"PyInstaller": types.ModuleType("PyInstaller"), "PyInstaller.utils": types.ModuleType("PyInstaller.utils"),
                 "PyInstaller.utils.hooks": stub}.items():
        monkeypatch.setitem(sys.modules, k, v)
    monkeypatch.delenv("REDEVOPS_LICENSES_DIR", raising=False)
    for var, val in (("SIDECAR_FLAVOUR", flavour), ("SIDECAR_LAYOUT", layout)):
        if val is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, val)
    monkeypatch.setattr(sys, "platform", "darwin")
    code = (PK / "redevops-sidecar.spec").read_text(encoding="utf-8")
    rec = lambda *a, **k: "x"  # noqa: E731
    exec(compile(code, "redevops-sidecar.spec", "exec"),
         {"Analysis": Analysis, "PYZ": rec, "EXE": rec, "COLLECT": rec, "BUNDLE": rec, "__name__": "spec", "SPECPATH": str(PK)})
    return seen["analysis"]


@pytest.mark.parametrize("flavour", [None, "", "default"])
def test_default_flavour_keeps_the_analysis(monkeypatch, flavour):
    a = _exec_spec(monkeypatch, flavour, None)
    assert a["runtime_hooks"] == []
    assert not set(mas_bundle.MAS_EXCLUDED) & set(a["excludes"])
    assert "agentic_os.mission.pair_real" in a["hiddenimports"] and "agentic_os.views" in a["hiddenimports"]


def test_mas_flavour_excludes_the_store_modules_and_adds_the_runtime_hook(monkeypatch):
    a = _exec_spec(monkeypatch, "mas")
    assert set(mas_bundle.MAS_EXCLUDED) <= set(a["excludes"])
    assert not set(mas_bundle.MAS_EXCLUDED) & set(a["hiddenimports"])
    assert "agentic_os.projects_api" in a["hiddenimports"]
    (hook,) = a["runtime_hooks"]
    assert Path(hook) == PK / "pyi_rth_mas_distribution.py" and Path(hook).is_file()


def test_the_spec_and_the_checker_agree_on_the_store_exclusions():
    import ast
    spec = (PK / "redevops-sidecar.spec").read_text(encoding="utf-8")
    (value,) = re.findall(r"^MAS_EXCLUDED = (\(.*\))$", spec, re.M)
    assert ast.literal_eval(value) == mas_bundle.MAS_EXCLUDED


def test_mas_flavour_needs_onedir_and_unknown_flavours_stop(monkeypatch):
    with pytest.raises(AssertionError, match="needs SIDECAR_LAYOUT=onedir"):
        _exec_spec(monkeypatch, "mas", None)
    with pytest.raises(AssertionError, match="SIDECAR_FLAVOUR"):
        _exec_spec(monkeypatch, "appstore")


def test_the_probe_spec_still_finds_the_runtime_hook(monkeypatch):
    # the trusted-import probe execs the sidecar spec with SPECPATH = packaging/probes
    monkeypatch.setattr(sys, "platform", "darwin")
    code = (PK / "redevops-sidecar.spec").read_text(encoding="utf-8")
    assert "os.path.dirname(_spec_dir)" in code
    assert (PK / "probes").is_dir()


def test_build_sidecar_validates_the_flavour():
    s = (PK / "build-sidecar.sh").read_text(encoding="utf-8")
    assert 'SIDECAR_FLAVOUR="${SIDECAR_FLAVOUR:-default}"' in s and "export SIDECAR_FLAVOUR" in s


# ---- 3. mas_bundle.py ---------------------------------------------------------------------------------------------------
def _macho(signed: bool = True, minos=(12, 0, 0), filetype: int = 2, cpu: int = 0x0100000C, extra: bytes = b"",
           plist: bytes | None = None) -> bytes:
    cmds = (0x32).to_bytes(4, "little") + (24).to_bytes(4, "little") + (1).to_bytes(4, "little") \
        + ((minos[0] << 16) | (minos[1] << 8) | minos[2]).to_bytes(4, "little") + (0x1A0000).to_bytes(4, "little") + (0).to_bytes(4, "little")
    n = 1
    if signed:
        cmds += (0x1D).to_bytes(4, "little") + (16).to_bytes(4, "little") + (0).to_bytes(8, "little")
        n += 1
    body = b""
    if plist is not None:                              # LC_SEGMENT_64 __TEXT with one section __info_plist, its bytes right after the commands
        off = 32 + len(cmds) + 152
        sect = b"__info_plist".ljust(16, b"\0") + b"__TEXT".ljust(16, b"\0") + (0).to_bytes(8, "little") + len(plist).to_bytes(8, "little") \
            + off.to_bytes(4, "little") + b"\0" * 28
        seg = (0x19).to_bytes(4, "little") + (152).to_bytes(4, "little") + b"__TEXT".ljust(16, b"\0") + b"\0" * 32 \
            + (5).to_bytes(4, "little") + (5).to_bytes(4, "little") + (1).to_bytes(4, "little") + (0).to_bytes(4, "little")
        cmds += seg + sect
        n += 1
        body = plist
    hdr = b"\xcf\xfa\xed\xfe" + cpu.to_bytes(4, "little") + (0).to_bytes(4, "little") + filetype.to_bytes(4, "little") \
        + n.to_bytes(4, "little") + len(cmds).to_bytes(4, "little") + (0).to_bytes(8, "little")
    return hdr + cmds + body + extra


def _helper(bundle_id: str = "") -> bytes:
    """A fake helper with its embedded Info.plist (build-mas.sh: mas_bundle.py helper-plist + deploy/mcp-helper/build.rs)."""
    return _macho(plist=mas_bundle.helper_info_plist(bundle_id or BUNDLE_ID))


def _icns(types_=("ic10", "ic09")) -> bytes:
    body = b"".join(t.encode() + (16).to_bytes(4, "big") + b"\0" * 8 for t in types_)
    return b"icns" + (8 + len(body)).to_bytes(4, "big") + body


def _fake_app(tmp: Path, **over) -> Path:
    app = tmp / "rAIls Apps.app"
    c = app / "Contents"
    for d in ("MacOS", "Frameworks/pkg", "Resources"):
        (c / d).mkdir(parents=True, exist_ok=True)
    info = {"CFBundleIdentifier": BUNDLE_ID, "CFBundleExecutable": "agentic-r0prime", "CFBundleIconFile": "icon.icns",
            "CFBundleVersion": "0.1.11", "CFBundleShortVersionString": "0.1.11", "LSMinimumSystemVersion": "12.0",
            "LSApplicationCategoryType": "public.app-category.developer-tools"}
    (c / "Info.plist").write_bytes(plistlib.dumps(info))
    (c / "MacOS" / "agentic-r0prime").write_bytes(over.get("main", _macho()))
    side = b"agentic_os.projects_api pyi_rth_mas_distribution " + over.get("sidecar_extra", b"")
    (c / "MacOS" / "redevops-sidecar").write_bytes(_macho(extra=side))
    (c / "MacOS" / "rails-mcp").write_bytes(_helper())
    (c / "Frameworks" / "libpython3.12.dylib").write_bytes(over.get("lib", _macho(filetype=6)))
    (c / "Frameworks" / "pkg" / "_ext.so").write_bytes(_macho(filetype=8))
    os.symlink("../Frameworks/pkg", c / "Resources" / "pkg")
    (c / "Resources" / "icon.icns").write_bytes(over.get("icon", _icns()))
    shutil.copy(STORE / "PrivacyInfo.xcprivacy", c / "Resources" / "PrivacyInfo.xcprivacy")
    mas_bundle.merge_info(app, STORE / "Info.plist.additions.plist", "7", BUNDLE_ID)
    return app


def _checks(app: Path, **kw) -> dict:
    rep = mas_bundle.check(app, BUNDLE_ID, STORE / "Info.plist.additions.plist", **kw)
    return {r["check"]: r for r in rep["checks"]}


def test_macho_info_reads_signature_arch_and_minimum(tmp_path):
    p = tmp_path / "m"
    p.write_bytes(_macho(signed=False, minos=(11, 0, 0)))
    (s,) = mas_bundle.macho_info(p)["slices"]
    assert s == {"arch": "arm64", "parsed": True, "signed": False, "minos": "11.0.0", "sdk": "26.0.0"}
    fat_inner = _macho(cpu=0x01000007)
    fat = b"\xca\xfe\xba\xbe" + (1).to_bytes(4, "big") + (0x01000007).to_bytes(4, "big") + (3).to_bytes(4, "big") \
        + (32).to_bytes(4, "big") + len(fat_inner).to_bytes(4, "big") + (5).to_bytes(4, "big") + b"\0" * 4 + fat_inner
    p.write_bytes(fat)
    (s,) = mas_bundle.macho_info(p)["slices"]
    assert s["arch"] == "x86_64" and s["signed"] is True


def test_merge_info_sets_the_store_keys_and_the_build_number(tmp_path):
    app = _fake_app(tmp_path)
    info = _plist(app / "Contents" / "Info.plist")
    assert info["CFBundleVersion"] == "7" and info["CFBundleShortVersionString"] == "1.0"
    assert info["LSApplicationCategoryType"] == "public.app-category.business" and info["ITSAppUsesNonExemptEncryption"] is False
    with pytest.raises(SystemExit, match="build number"):
        mas_bundle.merge_info(app, STORE / "Info.plist.additions.plist", "1a", BUNDLE_ID)
    with pytest.raises(SystemExit, match="CFBundleIdentifier"):
        mas_bundle.merge_info(app, STORE / "Info.plist.additions.plist", "8", BUNDLE_ID + ".other")


def test_sign_plan_is_inside_out_with_explicit_identifiers(tmp_path):
    plan = mas_bundle.sign_plan(_fake_app(tmp_path), BUNDLE_ID)
    assert [e["role"] for e in plan] == ["library", "library", "helper", "executable", "main"]
    assert plan[0]["path"] == "Contents/Frameworks/pkg/_ext.so"         # deepest first
    ids = {e["path"]: e["identifier"] for e in plan}
    assert ids["Contents/MacOS/redevops-sidecar"] == BUNDLE_ID + ".sidecar"
    assert ids["Contents/MacOS/rails-mcp"] == BUNDLE_ID + ".rails-mcp"           # its sandbox container is named after it
    assert ids["Contents/MacOS/agentic-r0prime"] == BUNDLE_ID
    assert ids["Contents/Frameworks/libpython3.12.dylib"] == BUNDLE_ID + ".Frameworks.libpython3.12.dylib"
    assert ids["Contents/Frameworks/pkg/_ext.so"] == BUNDLE_ID + ".Frameworks.pkg.-ext.so"


def test_every_static_check_passes_on_a_good_bundle(tmp_path):
    checks = _checks(_fake_app(tmp_path))
    assert all(r["ok"] for r in checks.values()), {k: r for k, r in checks.items() if not r["ok"]}
    assert set(checks) >= {"info.bundle_id", "info.versions", "info.encryption_exempt", "info.store_keys", "info.no_ats_loosening",
                           "privacy_manifest", "icon_1024", "macho.all_signed", "macho.placement", "macho.arm64",
                           "info.minimum_for_arm64_only", "macho.minos_within_minimum", "launcher.no_docker", "sidecar.store_exclusions",
                           "helper.mcp", "helper.info_plist"}


@pytest.mark.parametrize("mutate,check", [
    (lambda app: (app / "Contents/Resources/PrivacyInfo.xcprivacy").unlink(), "privacy_manifest"),
    (lambda app: (app / "Contents/MacOS/agentic-r0prime").write_bytes(_macho(extra=b"docker compose up")), "launcher.no_docker"),
    (lambda app: (app / "Contents/MacOS/agentic-r0prime").write_bytes(_macho(signed=False)), "macho.all_signed"),
    (lambda app: (app / "Contents/Resources/stray.dylib").write_bytes(_macho(filetype=6)), "macho.placement"),
    (lambda app: (app / "Contents/Frameworks/libpython3.12.dylib").write_bytes(_macho(minos=(13, 0, 0), filetype=6)),
     "macho.minos_within_minimum"),
    (lambda app: (app / "Contents/Frameworks/libpython3.12.dylib").write_bytes(_macho(cpu=0x01000007, filetype=6)), "macho.arm64"),
    (lambda app: (app / "Contents/Resources/icon.icns").write_bytes(_icns(("ic09",))), "icon_1024"),
    (lambda app: (app / "Contents/MacOS/redevops-sidecar").write_bytes(_macho(extra=b"agentic_os.projects_api pyi_rth_mas_distribution "
                                                                                    b"agentic_os.mission.pair_real")), "sidecar.store_exclusions"),
    (lambda app: (app / "Contents/MacOS/redevops-sidecar").write_bytes(_macho(extra=b"agentic_os.projects_api")), "sidecar.store_exclusions"),
    (lambda app: (app / "Contents/MacOS/redevops-sidecar").write_bytes(_macho(extra=b"pyi_rth_mas_distribution")), "sidecar.store_exclusions"),
    (lambda app: (app / "Contents/MacOS/rails-mcp").unlink(), "helper.mcp"),
    (lambda app: (app / "Contents/MacOS/rails-mcp").write_bytes(_macho(filetype=6)), "helper.mcp"),
    (lambda app: (app / "Contents/MacOS/rails-mcp").unlink(), "helper.info_plist"),
    (lambda app: (app / "Contents/MacOS/rails-mcp").write_bytes(_macho()), "helper.info_plist"),            # no embedded Info.plist
    (lambda app: (app / "Contents/MacOS/rails-mcp").write_bytes(_helper("io.example.other")), "helper.info_plist"),
])
def test_each_static_check_fails_on_its_defect(tmp_path, mutate, check):
    app = _fake_app(tmp_path)
    mutate(app)
    checks = _checks(app)
    assert checks[check]["ok"] is False, checks[check]


def test_the_helper_info_plist_is_padded_and_can_be_renamed_in_place_for_a_scratch_copy(tmp_path):
    body = mas_bundle.helper_info_plist(BUNDLE_ID)
    assert len(body) == mas_bundle.HELPER_PLIST_SIZE
    assert plistlib.loads(body.rstrip(b"\n")) == {"CFBundleIdentifier": BUNDLE_ID + ".rails-mcp", "CFBundleName": "rails-mcp",
                                                  "CFBundleInfoDictionaryVersion": "6.0"}
    f = tmp_path / "rails-mcp"
    f.write_bytes(_helper())
    size = f.stat().st_size
    mas_bundle.set_helper_bundle_id(f, "io.redevops.sandboxspike.test")
    assert f.stat().st_size == size
    assert mas_bundle.read_helper_plist(f)["CFBundleIdentifier"] == "io.redevops.sandboxspike.test.rails-mcp"
    f.write_bytes(_macho())
    with pytest.raises(SystemExit, match="no __TEXT,__info_plist"):
        mas_bundle.set_helper_bundle_id(f, "io.redevops.sandboxspike.test")
    f.write_bytes(_helper())
    with pytest.raises(SystemExit, match="longer than"):
        mas_bundle.set_helper_bundle_id(f, "x" * 2000)


@pytest.mark.parametrize("key,value,check", [
    ("ITSAppUsesNonExemptEncryption", True, "info.encryption_exempt"),
    ("NSAppTransportSecurity", {"NSAllowsArbitraryLoads": True}, "info.no_ats_loosening"),
    ("NSAppTransportSecurity", {"NSExceptionDomains": {"127.0.0.1": {}}}, "info.no_ats_loosening"),
    ("LSMinimumSystemVersion", "11.0", "info.minimum_for_arm64_only"),
    ("CFBundleIdentifier", BUNDLE_ID + ".x", "info.bundle_id"),
    ("CFBundleVersion", "build-7", "info.versions"),
    ("LSApplicationCategoryType", "public.app-category.developer-tools", "info.store_keys"),
    ("NSLocalNetworkUsageDescription", "", "info.store_keys"),
    ("CFBundleDocumentTypes", [{"CFBundleTypeRole": "Editor", "LSItemContentTypes": ["public.folder"]}], "info.store_keys"),
])
def test_each_info_plist_check_fails_on_its_defect(tmp_path, key, value, check):
    app = _fake_app(tmp_path)
    p = app / "Contents" / "Info.plist"
    info = _plist(p)
    info[key] = value
    p.write_bytes(plistlib.dumps(info))
    assert _checks(app)[check]["ok"] is False


def _profile(tmp: Path, **over) -> Path:
    prof = {"Name": "rAIls Apps MAS", "TeamIdentifier": ["TEAMID1234"], "Platform": ["OSX"], "UUID": "u-1",
            "ExpirationDate": dt.datetime(2099, 1, 1),
            "Entitlements": {"com.apple.application-identifier": f"TEAMID1234.{BUNDLE_ID}",
                             "com.apple.developer.team-identifier": "TEAMID1234"}}
    prof.update(over)
    p = tmp / "embedded.provisionprofile"
    p.write_bytes(b"0\x82\x10\x00 CMS header bytes " + plistlib.dumps(prof) + b" signature bytes \x00\x01")
    return p


def test_a_mas_profile_supplies_the_identifiers_of_the_app_entitlements(tmp_path):
    ent = mas_bundle.render_entitlements(STORE / "app.entitlements.plist", _profile(tmp_path), BUNDLE_ID)
    assert ent["com.apple.application-identifier"] == f"TEAMID1234.{BUNDLE_ID}"
    assert ent["com.apple.developer.team-identifier"] == "TEAMID1234"
    assert ent["com.apple.security.app-sandbox"] is True
    adhoc = mas_bundle.render_entitlements(STORE / "app.entitlements.plist", None, None)
    assert not any(k.startswith("com.apple.application-identifier") or "team-identifier" in k for k in adhoc)


@pytest.mark.parametrize("over,msg", [
    ({"Entitlements": {"com.apple.application-identifier": "TEAMID1234.io.other"}}, "application identifier"),
    ({"ProvisionedDevices": ["abc"]}, "lists devices"),
    ({"ProvisionsAllDevices": True}, "lists devices"),
    ({"Platform": ["iOS"]}, "not macOS"),
    ({"ExpirationDate": dt.datetime(2020, 1, 1)}, "expired"),
    ({"TeamIdentifier": ["A", "B"]}, "teams"),
])
def test_a_wrong_profile_is_refused(tmp_path, over, msg):
    with pytest.raises(SystemExit, match=msg):
        mas_bundle.check_profile(mas_bundle.read_profile(_profile(tmp_path, **over)), BUNDLE_ID)


def test_the_tree_digest_follows_content_and_symlinks(tmp_path):
    app = _fake_app(tmp_path)
    d0 = mas_bundle.tree_digest(app)
    assert mas_bundle.tree_digest(app) == d0
    link = app / "Contents" / "Resources" / "pkg"
    link.unlink()
    os.symlink("../Frameworks", link)
    d1 = mas_bundle.tree_digest(app)
    assert d1 != d0
    (app / "Contents" / "Resources" / "icon.icns").write_bytes(_icns(("ic10",)))
    assert mas_bundle.tree_digest(app) != d1


DARWIN_XATTR = pytest.mark.skipif(sys.platform != "darwin" or not Path("/usr/bin/xattr").exists() or not Path("/usr/bin/codesign").exists(),
                                  reason="needs macOS, xattr and codesign")
QUARANTINE = "0081;00000000;Safari;"


def _quarantine(p: Path) -> None:
    # -s: the attribute of a symbolic link itself, as a download or a copy can leave it
    subprocess.run(["/usr/bin/xattr", "-s", "-w", mas_bundle.QUARANTINE_XATTR, QUARANTINE, str(p)], check=True, capture_output=True)


@DARWIN_XATTR
def test_the_signed_checks_flag_a_quarantined_file(tmp_path):
    app = _fake_app(tmp_path)
    assert mas_bundle.quarantined(app) == []
    for p in (app / "Contents" / "Info.plist", app / "Contents" / "Resources" / "pkg"):
        _quarantine(p)
    (app / "Contents" / "embedded.provisionprofile").write_bytes(b"profile")
    _quarantine(app / "Contents" / "embedded.provisionprofile")
    assert mas_bundle.quarantined(app) == ["Contents/Info.plist", "Contents/Resources/pkg", "Contents/embedded.provisionprofile"]
    q = _checks(app, signed=True)["xattr.no_quarantine"]
    assert q["ok"] is False and "Contents/embedded.provisionprofile" in q["detail"], q
    subprocess.run(["/usr/bin/xattr", "-drs", mas_bundle.QUARANTINE_XATTR, str(app)], check=True, capture_output=True)
    assert _checks(app, signed=True)["xattr.no_quarantine"]["ok"] is True
    assert "xattr.no_quarantine" not in _checks(app), "a check of the signed app only"


# ---- 4. shell scripts (static) ------------------------------------------------------------------------------------------
def _code(name: str) -> str:
    return "\n".join(l for l in (MACOS / name).read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#"))


def test_sign_script_signs_inside_out_without_deep_or_keychain_tools():
    s = _code("sign-mas.sh")
    sign_lines = [l for l in s.splitlines() if re.search(r"\bcodesign\b.*--sign", l)]
    assert len(sign_lines) == 4 and not any("--deep" in l for l in sign_lines)
    helper_line = next(l for l in sign_lines if l.lstrip().startswith("helper)"))
    assert '--entitlements "$ENT_HELPER"' in helper_line and "mcp-helper.entitlements.plist" in s
    assert all('-i "$' in l for l in sign_lines)
    assert "mas_bundle.py\" sign-plan" in s
    assert "--options" not in s and "runtime" not in " ".join(sign_lines)
    assert not re.search(r"(^|[\s;(|&])security\s", s), "no security CLI"
    assert "--timestamp=none" in s
    assert 'productbuild --component "$APP" /Applications --sign "$INSTALLER_ID"' in s
    assert 'productbuild --component "$APP" /Applications "$PKG"' in s


def test_sign_script_clears_the_quarantine_before_signing_and_refuses_it_before_packaging():
    s = _code("sign-mas.sh")
    # macOS cp propagates com.apple.quarantine even with -X; cat writes a new file without it
    assert 'cat "$PROFILE" > "$APP/Contents/embedded.provisionprofile"' in s and not re.search(r'\bcp\b[^\n]*"\$PROFILE"', s)
    strip = s.index('xattr -drs com.apple.quarantine "$APP" || true')
    first_sign = min(m.start() for m in re.finditer(r"\bcodesign\b[^\n]*--sign", s))
    refuse = s.index('find "$APP" -xattrname com.apple.quarantine')
    assert s.index("ditto ") < s.index('> "$APP/Contents/embedded.provisionprofile"') < strip < first_sign
    assert s.rindex('codesign --force --sign "$APP_ID"') < refuse < s.index("productbuild --component")


def test_build_script_runs_the_store_flavour_in_order():
    s = _code("build-mas.sh")
    order = ["build-wheelhouse.sh", "build-sidecar.sh", "build-notices.sh", "REDEVOPS_LICENSES_DIR", "stage-sidecar.sh", "build-launcher.sh",
             "deploy/mcp-helper", "embed-onedir-sidecar.sh", 'install -m 0755 "$HELPER_BIN" "$APP/Contents/MacOS/rails-mcp"',
             "mas_bundle.py\" info", "PrivacyInfo.xcprivacy", "mas_bundle.py\" check", "sign-mas.sh"]
    pos = [s.index(x) for x in order]
    assert pos == sorted(pos)
    assert "cargo build --release --locked --target aarch64-apple-darwin" in s and 'MACOSX_DEPLOYMENT_TARGET="$MINOS"' in s
    # the helper's own Info.plist is written for this bundle id and embedded at link time (deploy/mcp-helper/build.rs)
    assert s.index('mas_bundle.py" helper-plist --bundle-id "$BUNDLE_ID"') < s.index("cargo build --release --locked")
    assert 'RAILS_MCP_INFO_PLIST="$HELPER_PLIST"' in s
    rs = (ROOT / "deploy" / "mcp-helper" / "build.rs").read_text(encoding="utf-8")
    assert "RAILS_MCP_INFO_PLIST" in rs and "-Wl,-sectcreate,__TEXT,__info_plist," in rs and "rerun-if-env-changed" in rs
    assert "export SIDECAR_LAYOUT=onedir SIDECAR_FLAVOUR=mas" in s
    assert "env -u LAUNCHER_ADHOC_SIGN LAUNCHER_BUNDLES=app LAUNCHER_CONFIG=" in s


def test_owner_script_passes_the_api_key_by_path_and_prints_no_secret():
    s = _code("owner-sign-upload-mas.sh")
    assert '--p8-file-path "$P8"' in s and "xcrun altool --validate-app" in s and "xcrun altool --upload-package" in s
    assert not re.search(r'(cat|head|tail|less|base64|openssl)[^\n]*"\$P8"', s)
    assert not re.search(r'echo[^\n]*\$(KEY_ID|ISSUER|P8)\b', s)
    assert "MAS_MODE=real" in s and "set -x" not in s.replace("set +x", "")
    assert not re.search(r"(^|[\s;(|&])security\s", s)


def test_launcher_build_refuses_the_overlay_with_the_bundler_seal():
    s = (PK / "build-launcher.sh").read_text(encoding="utf-8")
    assert 'BUNDLES+=(--config "$LAUNCHER_CONFIG")' in s and "LAUNCHER_CONFIG and LAUNCHER_ADHOC_SIGN=1 do not go together" in s


def test_sign_script_adhoc_mode_refuses_a_real_identity(tmp_path):
    app = tmp_path / "X.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "MAS_APP_IDENTITY": "Apple Distribution: X (T)"}
    r = subprocess.run(["bash", str(MACOS / "sign-mas.sh"), str(app), str(tmp_path / "out")], env=env, capture_output=True, text=True)
    # off macOS the script stops first with "macOS only" (CI runs this module on Linux)
    expected = "MAS_MODE=adhoc with a real identity" if sys.platform == "darwin" else "macOS only"
    assert r.returncode != 0 and expected in r.stderr, r.stderr
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "MAS_MODE": "real",
           "MAS_APP_IDENTITY": "Developer ID Application: X (T)", "MAS_INSTALLER_IDENTITY": "i", "MAS_PROVISIONING_PROFILE": "/nonexistent"}
    r = subprocess.run(["bash", str(MACOS / "sign-mas.sh"), str(app), str(tmp_path / "out")], env=env, capture_output=True, text=True)
    assert r.returncode != 0 and ("Developer ID" in r.stderr or "macOS only" in r.stderr)


# ---- 5. ad-hoc end to end (macOS) ---------------------------------------------------------------------------------------
def _small_unsigned_app(tmp_path: Path) -> tuple[Path, dict]:
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.c").write_text('int main(void){return 0;}\n')
    (src / "side.c").write_text('const char *m[] = {"agentic_os.projects_api", "pyi_rth_mas_distribution"};\n'
                                'int main(void){return m[0][0] == 0;}\n')
    (src / "lib.c").write_text("int f(void){return 1;}\n")
    app = tmp_path / "in" / "rAIls Apps.app"
    c = app / "Contents"
    for d in ("MacOS", "Frameworks/pkg", "Resources"):
        (c / d).mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "MACOSX_DEPLOYMENT_TARGET": "12.0"}
    (src / "helper-Info.plist").write_bytes(mas_bundle.helper_info_plist(BUNDLE_ID))     # as build-mas.sh + deploy/mcp-helper/build.rs
    for out, srcf, extra in ((c / "MacOS" / "agentic-r0prime", "main.c", []), (c / "MacOS" / "redevops-sidecar", "side.c", []),
                             (c / "MacOS" / "rails-mcp", "main.c", [f"-Wl,-sectcreate,__TEXT,__info_plist,{src / 'helper-Info.plist'}"]),
                             (c / "Frameworks" / "libx.dylib", "lib.c", ["-dynamiclib"]), (c / "Frameworks" / "pkg" / "_e.so", "lib.c", ["-bundle"])):
        subprocess.run(["cc", "-arch", "arm64", *extra, "-o", str(out), str(src / srcf)], env=env, check=True, capture_output=True)
    os.symlink("../Frameworks/pkg", c / "Resources" / "pkg")
    (c / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": BUNDLE_ID, "CFBundleExecutable": "agentic-r0prime",
                                                   "CFBundlePackageType": "APPL", "CFBundleName": "rAIls Apps",
                                                   "CFBundleIconFile": "icon.icns"}))
    (c / "Resources" / "icon.icns").write_bytes(_icns())
    shutil.copy(STORE / "PrivacyInfo.xcprivacy", c / "Resources" / "PrivacyInfo.xcprivacy")
    mas_bundle.merge_info(app, STORE / "Info.plist.additions.plist", "1", BUNDLE_ID)
    return app, env


@DARWIN_CC
def test_sign_script_signs_a_small_bundle_ad_hoc_and_its_checks_pass(tmp_path):
    app, env = _small_unsigned_app(tmp_path)
    digest = mas_bundle.tree_digest(app)
    out = tmp_path / "out"
    r = subprocess.run(["bash", str(MACOS / "sign-mas.sh"), str(app), str(out)], env=dict(env, MAS_PYTHON=sys.executable),
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    assert mas_bundle.tree_digest(app) == digest, "the unsigned input is never changed"
    rep = json.loads((out / "check.json").read_text())
    by = {x["check"]: x for x in rep["checks"]}
    assert rep["ok"] and by["codesign.verify_strict_deep"]["ok"] and by["codesign.entitlements_per_role"]["ok"]
    assert by["codesign.identifiers"]["ok"] and by["codesign.helper_own_sandbox"]["ok"] and by["helper.mcp"]["ok"]
    assert by["helper.info_plist"]["ok"], by["helper.info_plist"]
    assert mas_bundle._entitlements_of(out / app.name / "Contents" / "MacOS" / "rails-mcp") == mas_bundle.HELPER_REQUIRED
    assert (out / "rAIls Apps.pkg").is_file()
    assert "Status: no signature" in r.stdout
    plan = (out / "sign-plan.txt").read_text().split("\n")
    assert plan[0].startswith("library ") and plan[-2].startswith("main ")
    assert by["xattr.no_quarantine"]["ok"]


@DARWIN_CC
def test_sign_script_clears_a_quarantined_input_and_packages_a_clean_app(tmp_path):
    # the input as a download leaves it: the bundle folder, a plist, a Mach-O, a symbolic link and a resource quarantined
    app, env = _small_unsigned_app(tmp_path)
    c = app / "Contents"
    marked = [app, c / "Info.plist", c / "MacOS" / "redevops-sidecar", c / "Resources" / "pkg", c / "Resources" / "PrivacyInfo.xcprivacy"]
    for p in marked:
        _quarantine(p)
    before = mas_bundle.quarantined(app)
    assert before == sorted([".", "Contents/Info.plist", "Contents/MacOS/redevops-sidecar", "Contents/Resources/PrivacyInfo.xcprivacy",
                             "Contents/Resources/pkg"])
    out = tmp_path / "out"
    r = subprocess.run(["bash", str(MACOS / "sign-mas.sh"), str(app), str(out)], env=dict(env, MAS_PYTHON=sys.executable),
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    signed = out / app.name
    assert mas_bundle.quarantined(signed) == []
    by = {x["check"]: x for x in json.loads((out / "check.json").read_text())["checks"]}
    assert by["xattr.no_quarantine"]["ok"] and by["codesign.verify_strict_deep"]["ok"], by["xattr.no_quarantine"]
    assert mas_bundle.quarantined(app) == before, "the unsigned input is never changed"
