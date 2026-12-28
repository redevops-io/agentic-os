# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec — freeze the Projects control plane + bootstrap brain into ONE binary (SIDECAR_LAYOUT=onedir: a directory, below).
# Built by packaging/build-sidecar.sh against the offline wheelhouse (Task 1). Target: CPython 3.12.
#
# The tricky bits for a FastAPI/uvicorn app that loads plugins dynamically:
#   • collect_submodules('agentic_os') — mission/connector modules are imported by name at runtime
#   • collect_submodules('uvicorn')    — uvicorn picks its event-loop/protocol impls dynamically
#   • collect_data_files('agentic_os') — ships the Projects UI bundle fetched at wheel build (agentic_os/projects_ui)
from PyInstaller.utils.hooks import collect_submodules, collect_data_files

hidden = collect_submodules("agentic_os") + collect_submodules("uvicorn") + [
    "anyio._backends._asyncio",
    "uvicorn.loops.auto", "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto", "uvicorn.lifespan.on",
]
# Shipped-but-unexercised: nothing in the serve/bootstrap import closure imports `knowledge-frontier` (AST scan,
# blocked-import run and frozen run: tests/test_sidecar_excludes.py), and its licence is an inference
# ([OWNER DECISION D-LIC-2]), so the frozen sidecar leaves it out. The two shim modules go with it: they cannot
# import without it.
UNEXERCISED = ("knowledge_frontier", "agentic_os.knowledge_frontier", "agentic_os.knowledge_frontier_backtest")
hidden = [h for h in hidden if h not in UNEXERCISED]
# Build-tool leftovers ([OWNER DECISION D-LIC-17]): PyInstaller's own `pyi_rth_setuptools` runtime hook pulls setuptools
# (130 modules, with its vendored jaraco.* / backports.* / wheel), `_distutils_hack` and `packaging` into the archive
# because setuptools sits in the freeze venv as a PyInstaller dependency. No first-party or shipped third-party module
# imports them (AST scan + frozen run: tests/test_sidecar_build_only_excludes.py), none of the three is in the shipped
# wheel lock, and none has a licence text in the notices. Leaving them out changes no behaviour.
BUILD_ONLY = ("setuptools", "pkg_resources", "_distutils_hack", "packaging")
# `site` ([D-NEW-3]): agentic_os/trusted_import.py imports it inside try/except ImportError to add site.getsitepackages() and the user site to
# the interpreter's trusted package directories. The import pulled `site`, `_sitebuiltins`, `pydoc`, `pydoc_data` and `rlcompleter` into
# the archive (1008 -> 1424 names). CPython 3.11+ carries `site` as a built-in FROZEN module, so excluding it from the archive changes
# nothing at run time (the frozen probe shows `site` loaded from the interpreter, origin "frozen", and the same verdicts with and without
# the exclusion); on an interpreter without it, `import site` raises ImportError and trusted_import falls back to sysconfig alone.
# (packaging/probes/trusted_import_probe.py, tests/test_frozen_trusted_import.py)
SITE_NOT_FROZEN = ("site",)
# context_runtime.contracts: contract facts of registered documents (agentic_os/knowledge/facts.py imports it inside a function; owner decision D-A2)
# context_runtime.ingest.docling: the client of the optional document worker for scanned PDF pages (agentic_os/knowledge/scan_pages.py imports it
# inside a function; standard library only, no model and no Docling: the worker is a separate program the person runs)
for opt in ("redevops_connectors", "duckdb", "pypdf", "context_runtime.contracts", "context_runtime.ingest.docling"):      # pypdf: PDF text of registered documents (agentic_os/knowledge/extract.py imports it inside a function)
    try:
        hidden += collect_submodules(opt)
    except Exception:
        pass  # optional; absent in a minimal build

datas = collect_data_files("agentic_os")  # includes agentic_os/projects_ui/** (the served UI)
# Licence and notice files travel inside the sidecar too (extracted with it at run time): the output of
# packaging/notices/stage_licenses.py. Fail the build if a directory is named but empty of the required files.
import os
_LIC = os.environ.get("REDEVOPS_LICENSES_DIR")
if _LIC:
    for _f in ("LICENSE", "LICENSE-COMMONS-CLAUSE", "LICENSE.md", "LICENSING.md", "THIRD_PARTY_NOTICES.txt", "SOURCE-OFFER.md", "about.json"):
        assert os.path.isfile(os.path.join(_LIC, _f)), f"REDEVOPS_LICENSES_DIR lacks {_f}"
    datas += [(_LIC, "Licenses")]

# Distribution flavour (SIDECAR_FLAVOUR, read here and by packaging/build-sidecar.sh):
#   default (unset)  every shipped build: the Developer ID DMG, Windows, Linux, the snap. Unchanged by this option.
#   mas              the Mac App Store build only (docs/release/MAC_APP_STORE.md, milestone M4); needs SIDECAR_LAYOUT=onedir.
#                    * MAS_EXCLUDED leaves code out of the archive that App Review does not accept or that the Store build never
#                      serves: the PAIR/Ollama installers (`installer -pkg`, `curl ... | sh`; Guidelines 2.4.5(iv), 2.5.2), the
#                      LibreOffice driver (runs a binary found on the system), and the legacy control-plane pages (not mounted
#                      by the desktop entry; they load Google Fonts). Nothing in the serve/bootstrap closure imports them.
#                    * a runtime hook sets AGENTIC_OS_DISTRIBUTION=mas before any application code runs, so built-in vendor
#                      endpoints are not used (agentic_os/distribution.py): the user names every endpoint.
SIDECAR_FLAVOUR = os.environ.get("SIDECAR_FLAVOUR") or "default"
assert SIDECAR_FLAVOUR in ("default", "mas"), f"SIDECAR_FLAVOUR must be default or mas, not {SIDECAR_FLAVOUR!r}"
MAS_EXCLUDED = ("agentic_os.mission.pair_real", "agentic_os.integrations.libreoffice_app", "agentic_os.control_plane", "agentic_os.views")
MAS_RUNTIME_HOOK = "pyi_rth_mas_distribution.py"
_flavour_excludes, _runtime_hooks = [], []
if SIDECAR_FLAVOUR == "mas":
    assert (os.environ.get("SIDECAR_LAYOUT") or "onefile") == "onedir", "SIDECAR_FLAVOUR=mas needs SIDECAR_LAYOUT=onedir"
    hidden = [h for h in hidden if h not in MAS_EXCLUDED]
    _flavour_excludes = list(MAS_EXCLUDED)
    _spec_dir = globals().get("SPECPATH") or os.getcwd()   # the probe spec runs this file with its own SPECPATH: search upwards
    _runtime_hooks = [next(os.path.join(d, MAS_RUNTIME_HOOK) for d in (_spec_dir, os.path.dirname(_spec_dir), os.path.join(_spec_dir, "packaging"))
                           if os.path.isfile(os.path.join(d, MAS_RUNTIME_HOOK)))]

a = Analysis(
    ["sidecar_main.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=_runtime_hooks,
    excludes=["tkinter", "matplotlib", "redevops_rag", "sentence_transformers", "torch", *UNEXERCISED, *BUILD_ONLY, *SITE_NOT_FROZEN,
              *_flavour_excludes],
    noarchive=False,
)
# [D-NEW-4] The interpreter's `_sysconfigdata__<platform>` holds the absolute path it is installed at; without this two builds with the
# interpreter at different paths differ in that one module (and so in the pass-1 SBOM digest and the Licenses files). The prefix becomes a
# fixed token in the module's source before the archive is written. See packaging/tools/normalise_sysconfigdata.py.
import sys
_here = globals().get("SPECPATH") or os.getcwd()
_pk = next(d for d in (_here, os.path.dirname(_here), os.path.join(_here, "packaging"))
           if os.path.isfile(os.path.join(d, "tools", "normalise_sysconfigdata.py")))
sys.path.insert(0, os.path.join(_pk, "tools"))
from normalise_sysconfigdata import normalise_pure
try:
    from PyInstaller.config import CONF as _CONF          # the module graph's code cache: PYZ uses it in preference to the source path
    _code_cache = _CONF["code_cache"].get(id(a.pure))
    assert _code_cache is not None, "PyInstaller keeps no code cache for Analysis.pure: update packaging/tools/normalise_sysconfigdata.py"
except ImportError:                                       # the spec tests run it with PyInstaller stubbed
    _code_cache = None
a.pure[:] = normalise_pure(a.pure, os.path.join(_pk, "build", "normalised"),
                           [sys.base_prefix, sys.prefix, sys.exec_prefix, sys.base_exec_prefix], code_cache=_code_cache)
# [W-ARM-1] Windows on Arm64: no Universal CRT copies (ucrtbase.dll, api-ms-win-*.dll) in the archive. PyInstaller would take them from
# the build host's own Windows installation, for which no redistribution basis is recorded; Windows 10+ always loads the system copy
# anyway. Every other platform is unchanged. See packaging/tools/windows_ucrt.py.
import sysconfig
from windows_ucrt import drop_ucrt
_binaries = drop_ucrt(a.binaries, sysconfig.get_platform())
if _binaries is not a.binaries:
    a.binaries[:] = _binaries
pyz = PYZ(a.pure)
# Layout of the frozen sidecar (SIDECAR_LAYOUT, read here and by packaging/build-sidecar.sh):
#   onefile (default)  ONE executable that unpacks its libraries and data to $TMPDIR/_MEIxxxx at every start. Every shipped build
#                      uses it: the Developer ID DMG, Windows, Linux, the snap. Unset or "onefile" builds exactly what it always built.
#   onedir             the Mac App Store flavour only (docs/release/MAC_APP_STORE.md, milestone M1). The App Sandbox refuses the
#                      onefile bootloader its SysV sync semaphore ("[PYI-30107:ERROR] Failed to initialize sync semaphore!",
#                      semctl: Operation not permitted), and App Review refuses code unpacked outside the signed bundle. onedir
#                      unpacks nothing: COLLECT writes dist/onedir/redevops-sidecar/{redevops-sidecar, sidecar-runtime/}, and on
#                      macOS BUNDLE also writes dist/onedir/redevops-sidecar.app with PyInstaller's own code-signing layout
#                      (Mach-O files in Contents/Frameworks, data in Contents/Resources, cross-linked by relative symlinks).
#                      packaging/stage-sidecar.sh and packaging/macos/embed-onedir-sidecar.sh carry that layout into the launcher
#                      .app; the bootloader of Contents/MacOS/redevops-sidecar then finds its files in Contents/Frameworks.
SIDECAR_LAYOUT = os.environ.get("SIDECAR_LAYOUT") or "onefile"
assert SIDECAR_LAYOUT in ("onefile", "onedir"), f"SIDECAR_LAYOUT must be onefile or onedir, not {SIDECAR_LAYOUT!r}"
# The onedir contents directory beside the executable when it runs OUTSIDE a .app (the build smoke test, a future Linux or Windows
# onedir). Inside X.app/Contents/MacOS the bootloader ignores it and uses X.app/Contents/Frameworks.
SIDECAR_CONTENTS_DIRECTORY = "sidecar-runtime"
_exe_options = dict(
    name="redevops-sidecar",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
    console=True,            # a background service; the launcher owns the window/tray
    disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
)
if SIDECAR_LAYOUT == "onefile":
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], **_exe_options)
else:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, contents_directory=SIDECAR_CONTENTS_DIRECTORY, **_exe_options)
    # the name stays a single literal (above): packaging/probes/trusted-import-probe.spec rewrites it
    coll = COLLECT(exe, a.binaries, a.datas, name=_exe_options["name"], strip=False, upx=False)
    if sys.platform == "darwin":
        # Only the layout of this bundle is used (its Contents/Frameworks and Contents/Resources); its Info.plist, icon and
        # ad-hoc signature are not shipped. The executable that is staged is the COLLECT one (packaging/stage-sidecar.sh).
        app = BUNDLE(coll, name="redevops-sidecar.app", bundle_identifier="io.redevops.sidecar.onedir-layout")
