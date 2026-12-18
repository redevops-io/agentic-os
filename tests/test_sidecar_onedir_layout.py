"""The onedir sidecar of the Mac App Store flavour (SIDECAR_LAYOUT=onedir, docs/release/MAC_APP_STORE.md "Onedir sidecar").

1. Spec: unset or "onefile" freezes exactly the one EXE it always froze (every shipped build); "onedir" adds COLLECT (and BUNDLE on
   macOS, for the code-signing layout); any other value stops the build.
2. stage-sidecar.sh: onefile staging is unchanged; onedir stages the COLLECT executable as the externalBin and copies the BUNDLE's
   Contents/Frameworks + Contents/Resources with their symlinks.
3. embed-onedir-sidecar.sh (post-bundle step): merges the staged tree into an .app; refuses a foreign executable, a name clash and a
   symlink that leaves the bundle.
4. macho_sign_order.py: inside-out order (libraries, nested executables, main executable), by Mach-O magic.
5. SBOM: a onedir directory is read as one archive (executable PKG + contents directory), named as the onefile PKG names it.
6. compare_builds.py: a onedir tree is compared file by file, symlinks by target.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PK = ROOT / "packaging"
sys.path.insert(0, str(PK))
sys.path.insert(0, str(PK / "tools"))
sys.path.insert(0, str(PK / "macos"))

from sbom import archive as sbom_archive  # noqa: E402
from sbom import common_cli  # noqa: E402
import compare_builds  # noqa: E402
import macho_sign_order  # noqa: E402

DARWIN_ONLY = pytest.mark.skipif(sys.platform != "darwin", reason="ditto and the .app layout are macOS-only")
NEEDS_SHASUM = pytest.mark.skipif(shutil.which("shasum") is None, reason="shasum not on PATH")


# ---- 1. spec ------------------------------------------------------------------------------------------------------------
def _exec_spec(monkeypatch, layout: str | None, platform: str = "darwin") -> dict:
    calls: dict = {"EXE": [], "COLLECT": [], "BUNDLE": []}
    sentinels = {"binaries": object(), "datas": object(), "scripts": object()}

    class Analysis:
        def __init__(self, scripts, **kw):
            self.pure = []
            self.scripts = sentinels["scripts"]
            self.binaries = sentinels["binaries"]
            self.datas = sentinels["datas"]

    def rec(kind):
        def f(*a, **k):
            calls[kind].append((a, k))
            return kind
        return f

    stub = types.ModuleType("PyInstaller.utils.hooks")
    stub.collect_submodules = lambda name: [name]
    stub.collect_data_files = lambda name: []
    for k, v in {"PyInstaller": types.ModuleType("PyInstaller"), "PyInstaller.utils": types.ModuleType("PyInstaller.utils"),
                 "PyInstaller.utils.hooks": stub}.items():
        monkeypatch.setitem(sys.modules, k, v)
    monkeypatch.delenv("REDEVOPS_LICENSES_DIR", raising=False)
    if layout is None:
        monkeypatch.delenv("SIDECAR_LAYOUT", raising=False)
    else:
        monkeypatch.setenv("SIDECAR_LAYOUT", layout)
    monkeypatch.setattr(sys, "platform", platform)
    code = (PK / "redevops-sidecar.spec").read_text(encoding="utf-8")
    exec(compile(code, "redevops-sidecar.spec", "exec"),
         {"Analysis": Analysis, "PYZ": lambda *a, **k: "PYZ", "EXE": rec("EXE"), "COLLECT": rec("COLLECT"), "BUNDLE": rec("BUNDLE"),
          "__name__": "spec", "SPECPATH": str(PK)})
    calls["sentinels"] = sentinels
    return calls


ONEFILE_OPTIONS = dict(name="redevops-sidecar", debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=True,
                       disable_windowed_traceback=False, argv_emulation=False, target_arch=None, codesign_identity=None,
                       entitlements_file=None)


@pytest.mark.parametrize("layout", [None, "", "onefile"])
def test_default_layout_freezes_the_same_single_executable(monkeypatch, layout):
    c = _exec_spec(monkeypatch, layout)
    s = c["sentinels"]
    assert c["COLLECT"] == [] and c["BUNDLE"] == []
    assert len(c["EXE"]) == 1
    args, kw = c["EXE"][0]
    # binaries and data go INTO the executable, exactly as before the onedir option existed
    assert args == ("PYZ", s["scripts"], s["binaries"], s["datas"], [])
    assert kw == ONEFILE_OPTIONS


def test_onedir_layout_collects_a_directory_and_the_macos_bundle_layout(monkeypatch):
    c = _exec_spec(monkeypatch, "onedir", "darwin")
    s = c["sentinels"]
    (args, kw), = c["EXE"]
    assert args == ("PYZ", s["scripts"], [])
    assert kw == dict(ONEFILE_OPTIONS, exclude_binaries=True, contents_directory="sidecar-runtime")
    (cargs, ckw), = c["COLLECT"]
    assert cargs == ("EXE", s["binaries"], s["datas"]) and ckw == {"name": "redevops-sidecar", "strip": False, "upx": False}
    (bargs, bkw), = c["BUNDLE"]
    assert bargs == ("COLLECT",) and bkw["name"] == "redevops-sidecar.app"


def test_onedir_layout_has_no_bundle_off_macos(monkeypatch):
    c = _exec_spec(monkeypatch, "onedir", "linux")
    assert len(c["COLLECT"]) == 1 and c["BUNDLE"] == []


def test_an_unknown_layout_stops_the_build(monkeypatch):
    with pytest.raises(AssertionError, match="SIDECAR_LAYOUT"):
        _exec_spec(monkeypatch, "onedirr")


def test_build_scripts_keep_the_onefile_paths_as_default():
    build = (PK / "build-sidecar.sh").read_text(encoding="utf-8")
    assert 'SIDECAR_LAYOUT="${SIDECAR_LAYOUT:-onefile}"' in build and 'DISTPATH="$PK/dist"' in build
    assert '[ "$SIDECAR_LAYOUT" = onedir ] && DISTPATH="$PK/dist/onedir"' in build
    assert 'SIDECAR_DIST="$PK/dist/redevops-sidecar"' in (PK / "build-launcher.sh").read_text(encoding="utf-8")
    assert 'SIDECAR="$DIST/redevops-sidecar$EXE"' in (PK / "build-sbom.sh").read_text(encoding="utf-8")


# ---- 2. staging ---------------------------------------------------------------------------------------------------------
def _fake_root(tmp: Path) -> tuple[Path, dict]:
    """A copy of the scripts under test plus a fake rustc and a fake onedir/onefile build output."""
    root = tmp / "repo"
    (root / "packaging" / "macos").mkdir(parents=True)
    shutil.copy(PK / "stage-sidecar.sh", root / "packaging" / "stage-sidecar.sh")
    shutil.copy(PK / "macos" / "embed-onedir-sidecar.sh", root / "packaging" / "macos" / "embed-onedir-sidecar.sh")
    (root / "deploy" / "launcher" / "src-tauri").mkdir(parents=True)
    bindir = tmp / "bin"
    bindir.mkdir()
    rustc = bindir / "rustc"
    rustc.write_text("#!/bin/sh\necho 'host: aarch64-apple-darwin'\n")
    rustc.chmod(0o755)
    # the onefile path also stages the MCP helper (deploy/mcp-helper): a fake cargo that "builds" it into CARGO_TARGET_DIR
    (root / "deploy" / "mcp-helper").mkdir(parents=True)
    cargo = bindir / "cargo"
    cargo.write_text('#!/bin/sh\nmkdir -p "$CARGO_TARGET_DIR/release" && printf helper > "$CARGO_TARGET_DIR/release/rails-mcp"\n')
    cargo.chmod(0o755)
    one = root / "packaging" / "dist" / "onedir"
    exe = one / "redevops-sidecar" / "redevops-sidecar"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"\xcf\xfa\xed\xfe onedir executable")
    (one / "redevops-sidecar" / "sidecar-runtime").mkdir()
    c = one / "redevops-sidecar.app" / "Contents"
    (c / "Frameworks" / "pkg").mkdir(parents=True)
    (c / "Resources" / "data").mkdir(parents=True)
    (c / "Resources" / "Licenses").mkdir(parents=True)
    (c / "Frameworks" / "libx.dylib").write_bytes(b"\xcf\xfa\xed\xfe lib")
    (c / "Frameworks" / "pkg" / "_ext.so").write_bytes(b"\xcf\xfa\xed\xfe ext")
    (c / "Resources" / "data" / "f.txt").write_text("data")
    (c / "Resources" / "Licenses" / "LICENSE").write_text("licence text")
    (c / "Resources" / "icon-windowed.icns").write_bytes(b"icns")
    os.symlink("../Resources/data", c / "Frameworks" / "data")
    os.symlink("../Resources/Licenses", c / "Frameworks" / "Licenses")
    os.symlink("../Frameworks/libx.dylib", c / "Resources" / "libx.dylib")
    os.symlink("../Frameworks/pkg", c / "Resources" / "pkg")
    (root / "packaging" / "dist" / "redevops-sidecar").write_bytes(b"onefile executable")
    env = {"PATH": f"{bindir}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp)}
    return root, env


def _run(cmd, env, **kw):
    return subprocess.run(cmd, env=env, capture_output=True, text=True, **kw)


def test_stage_onefile_is_unchanged(tmp_path):
    root, env = _fake_root(tmp_path)
    r = _run(["bash", str(root / "packaging" / "stage-sidecar.sh")], env)
    assert r.returncode == 0, r.stderr
    staged = root / "deploy" / "launcher" / "src-tauri" / "binaries" / "redevops-sidecar-aarch64-apple-darwin"
    assert staged.read_bytes() == b"onefile executable"
    assert not (root / "deploy" / "launcher" / "src-tauri" / "sidecar-onedir").exists()
    helper = root / "deploy" / "launcher" / "src-tauri" / "binaries" / "rails-mcp-aarch64-apple-darwin"
    assert helper.read_bytes() == b"helper"                                                         # the helper is staged beside it


@DARWIN_ONLY
def test_stage_onedir_keeps_the_symlinked_layout(tmp_path):
    root, env = _fake_root(tmp_path)
    r = _run(["bash", str(root / "packaging" / "stage-sidecar.sh")], dict(env, SIDECAR_LAYOUT="onedir"))
    assert r.returncode == 0, r.stderr
    tauri = root / "deploy" / "launcher" / "src-tauri"
    staged = tauri / "binaries" / "redevops-sidecar-aarch64-apple-darwin"
    assert staged.read_bytes() == b"\xcf\xfa\xed\xfe onedir executable"
    tree = tauri / "sidecar-onedir"
    assert (tree / "EXECUTABLE.sha256").read_text().strip() == hashlib.sha256(staged.read_bytes()).hexdigest()
    assert os.readlink(tree / "Frameworks" / "data") == "../Resources/data"
    assert os.readlink(tree / "Resources" / "libx.dylib") == "../Frameworks/libx.dylib"
    assert (tree / "Frameworks" / "libx.dylib").is_file() and not (tree / "Frameworks" / "libx.dylib").is_symlink()
    assert not (tree / "Resources" / "icon-windowed.icns").exists()


# ---- 3. post-bundle step ------------------------------------------------------------------------------------------------
def _staged_app(tmp_path) -> tuple[Path, Path, dict]:
    root, env = _fake_root(tmp_path)
    r = _run(["bash", str(root / "packaging" / "stage-sidecar.sh")], dict(env, SIDECAR_LAYOUT="onedir"))
    assert r.returncode == 0, r.stderr
    app = tmp_path / "Launcher.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Resources" / "Licenses").mkdir(parents=True)
    (app / "Contents" / "Resources" / "Licenses" / "LICENSE").write_text("licence text")    # the launcher's own copy, identical
    (app / "Contents" / "Resources" / "icon.icns").write_bytes(b"launcher icon")
    shutil.copy(root / "deploy" / "launcher" / "src-tauri" / "binaries" / "redevops-sidecar-aarch64-apple-darwin",
                app / "Contents" / "MacOS" / "redevops-sidecar")
    return root, app, env


@DARWIN_ONLY
@NEEDS_SHASUM
def test_embed_merges_the_tree_and_keeps_symlinks(tmp_path):
    root, app, env = _staged_app(tmp_path)
    r = _run(["bash", str(root / "packaging" / "macos" / "embed-onedir-sidecar.sh"), str(app)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    c = app / "Contents"
    assert (c / "Frameworks" / "pkg" / "_ext.so").is_file()
    assert os.readlink(c / "Frameworks" / "data") == "../Resources/data" and (c / "Frameworks" / "data" / "f.txt").read_text() == "data"
    assert os.readlink(c / "Resources" / "pkg") == "../Frameworks/pkg"
    assert (c / "Resources" / "icon.icns").read_bytes() == b"launcher icon"


@DARWIN_ONLY
@NEEDS_SHASUM
def test_embed_refuses_a_foreign_executable(tmp_path):
    root, app, env = _staged_app(tmp_path)
    (app / "Contents" / "MacOS" / "redevops-sidecar").write_bytes(b"onefile executable")
    r = _run(["bash", str(root / "packaging" / "macos" / "embed-onedir-sidecar.sh"), str(app)], env)
    assert r.returncode != 0 and "not the staged onedir executable" in r.stderr


@DARWIN_ONLY
@NEEDS_SHASUM
@pytest.mark.parametrize("clash", ["Frameworks/libx.dylib", "Resources/data"])
def test_embed_refuses_to_overwrite(tmp_path, clash):
    root, app, env = _staged_app(tmp_path)
    p = app / "Contents" / clash
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("the launcher's own file")
    r = _run(["bash", str(root / "packaging" / "macos" / "embed-onedir-sidecar.sh"), str(app)], env)
    assert r.returncode != 0 and "already exists" in r.stderr


@DARWIN_ONLY
@NEEDS_SHASUM
def test_embed_refuses_differing_licences(tmp_path):
    root, app, env = _staged_app(tmp_path)
    (app / "Contents" / "Resources" / "Licenses" / "LICENSE").write_text("another text")
    r = _run(["bash", str(root / "packaging" / "macos" / "embed-onedir-sidecar.sh"), str(app)], env)
    assert r.returncode != 0 and "Resources/Licenses already exists" in r.stderr


@DARWIN_ONLY
@NEEDS_SHASUM
def test_embed_refuses_a_symlink_that_leaves_the_bundle(tmp_path):
    root, app, env = _staged_app(tmp_path)
    os.symlink("../../../../../outside", root / "deploy" / "launcher" / "src-tauri" / "sidecar-onedir" / "Frameworks" / "escape")
    (tmp_path / "outside").mkdir(exist_ok=True)
    r = _run(["bash", str(root / "packaging" / "macos" / "embed-onedir-sidecar.sh"), str(app)], env)
    assert r.returncode != 0 and ("outside the bundle" in r.stderr or "dangling" in r.stderr)


# ---- 4. signing order ---------------------------------------------------------------------------------------------------
def _macho(path: Path, filetype: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xcf\xfa\xed\xfe" + (0x0100000C).to_bytes(4, "little") + (0).to_bytes(4, "little")
                     + filetype.to_bytes(4, "little") + b"\0" * 16)


def test_sign_order_is_inside_out(tmp_path):
    app = tmp_path / "X.app"
    c = app / "Contents"
    c.mkdir(parents=True)
    import plistlib
    (c / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "launcher"}))
    _macho(c / "MacOS" / "launcher", 2)
    _macho(c / "MacOS" / "redevops-sidecar", 2)
    _macho(c / "Frameworks" / "libpython3.12.dylib", 6)
    _macho(c / "Frameworks" / "cryptography" / "hazmat" / "bindings" / "_rust.abi3.so", 6)
    _macho(c / "Frameworks" / "_cffi_backend.cpython-312-darwin.so", 8)
    os.symlink("../Frameworks/libpython3.12.dylib", c / "MacOS" / "linked")
    (c / "Resources").mkdir()
    (c / "Resources" / "base_library.zip").write_bytes(b"PK\x03\x04")
    (c / "Resources" / "Java.class").write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x34")   # class-file magic, not a universal binary
    order = macho_sign_order.sign_order(app)
    assert [e["role"] for e in order] == ["library", "library", "library", "executable", "main"]
    assert order[0]["path"] == "Contents/Frameworks/cryptography/hazmat/bindings/_rust.abi3.so"   # deepest first
    assert order[-2]["path"] == "Contents/MacOS/redevops-sidecar" and order[-1]["path"] == "Contents/MacOS/launcher"
    assert all("Resources" not in e["path"] and "linked" not in e["path"] for e in order)


# ---- 5. SBOM ------------------------------------------------------------------------------------------------------------
class _FakeExe:
    def __init__(self, path):
        self.path = Path(path)
        self.source_sha256 = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.pkg = ["PYZ-00.pyz", "sidecar_main", "pyi-contents-directory sidecar-runtime"]
        self.pkg_all = list(self.pkg)
        self.pyz = ["agentic_os", "agentic_os.local_serve"]

    def read(self, name):
        return b"script" if name == "sidecar_main" else None

    def pyz_read(self, mod):
        return b"code" if mod in self.pyz else None


def _onedir(tmp_path: Path) -> Path:
    d = tmp_path / "redevops-sidecar"
    (d / "sidecar-runtime" / "certifi").mkdir(parents=True)
    (d / "redevops-sidecar").write_bytes(b"exe")
    (d / "sidecar-runtime" / "certifi" / "cacert.pem").write_text("pem")
    (d / "sidecar-runtime" / "libpython3.12.dylib").write_bytes(b"lib")
    return d


def test_sbom_reads_a_onedir_build_as_one_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(sbom_archive, "ExecutableArchive", _FakeExe)
    d = _onedir(tmp_path)
    arc = sbom_archive.OnedirArchive(d)
    assert arc.pkg == ["PYZ-00.pyz", "sidecar_main", "certifi/cacert.pem", "libpython3.12.dylib"]
    assert arc.read("certifi/cacert.pem") == b"pem" and arc.read("sidecar_main") == b"script"
    assert arc.pyz_read("agentic_os") == b"code" and arc.has_bytes
    assert arc.source_sha256 == hashlib.sha256(b"exe").hexdigest()
    assert arc.source == "onedir:redevops-sidecar/redevops-sidecar+sidecar-runtime/"
    monkeypatch.setattr(common_cli, "OnedirArchive", sbom_archive.OnedirArchive)
    assert isinstance(common_cli.load_archive(types.SimpleNamespace(sidecar=str(d), pkg_listing=None)), sbom_archive.OnedirArchive)


def test_sbom_refuses_an_ambiguous_onedir(tmp_path, monkeypatch):
    monkeypatch.setattr(sbom_archive, "ExecutableArchive", _FakeExe)
    d = _onedir(tmp_path)
    (d / "another-dir").mkdir()
    with pytest.raises(ValueError, match="one contents directory"):
        sbom_archive.OnedirArchive(d)


# ---- 6. reproducibility comparison --------------------------------------------------------------------------------------
def test_compare_builds_compares_a_onedir_tree(tmp_path, monkeypatch):
    for side, payload, link in (("A", b"same", "../Resources/x"), ("B", b"same", "../Resources/y")):
        d = tmp_path / side / "sidecar-onedir"
        (d / "sidecar-runtime").mkdir(parents=True)
        (d / "redevops-sidecar").write_bytes(b"exe")
        (d / "sidecar-runtime" / "lib.dylib").write_bytes(payload)
        os.symlink(link, d / "sidecar-runtime" / "link")
    monkeypatch.setattr(sys, "argv", ["compare_builds.py", str(tmp_path / "A"), str(tmp_path / "B"),
                                      "--out", str(tmp_path / "r.md"), "--json", str(tmp_path / "r.json")])
    assert compare_builds.main() == 0
    rep = json.loads((tmp_path / "r.json").read_text())
    assert rep["sidecar_file"]["sha256_a"] == rep["sidecar_file"]["sha256_b"]
    assert rep["sidecar-onedir"]["names_equal"] and rep["sidecar-onedir"]["different"] == ["sidecar-runtime/link"]
