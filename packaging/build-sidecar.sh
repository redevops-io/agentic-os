#!/usr/bin/env bash
# Task 2 — freeze the Python runtime into a single self-contained sidecar binary.
# Consumes the offline wheelhouse from Task 1 (build-wheelhouse.sh must run first), so the app
# code carries NO git/network dependency. PyInstaller itself is a build-time tool (not shipped as a
# component, but its bootloader/hooks are inside the executable).
#
# Pinned: CPython $PYTHON_VERSION (exact), pip $PIP_VERSION, PyInstaller $PYINSTALLER_VERSION and its
# dependencies (setuptools, packaging, altgraph, macholib | pefile, pyinstaller-hooks-contrib) from
# locks/build-tools-<os>.lock with --require-hashes; the shipped wheels from locks/requirements-<os>.lock
# with --require-hashes (+ the first-party wheels from the wheelhouse, verified by hash against the
# wheelhouse manifest written by build-wheelhouse.sh).
#
# Output: packaging/dist/redevops-sidecar (Linux/macOS) or redevops-sidecar.exe (Windows),
#         packaging/dist/build-manifest.json (tool versions, input hashes, commit, artifact hash)
#
# SIDECAR_LAYOUT=onedir (the Mac App Store flavour only; default onefile, which every shipped build uses and which this
# variable leaves unchanged when unset): the same Analysis frozen as a directory instead of one file, written to
#         packaging/dist/onedir/redevops-sidecar/{redevops-sidecar, sidecar-runtime/}   (COLLECT)
#         packaging/dist/onedir/redevops-sidecar.app                                   (BUNDLE, macOS: the code-signing layout)
# Nothing is unpacked at run time. See the spec, packaging/stage-sidecar.sh and docs/release/MAC_APP_STORE.md ("Onedir sidecar").
set -euo pipefail
. "$(dirname "$0")/common.sh"
T0="$(now)"
WH="$PK/wheelhouse"
EXTRAS="projects,duckdb,documents"
SIDECAR_LAYOUT="${SIDECAR_LAYOUT:-onefile}"
case "$SIDECAR_LAYOUT" in onefile|onedir) ;; *) echo "SIDECAR_LAYOUT must be onefile or onedir, not '$SIDECAR_LAYOUT'"; exit 1 ;; esac
export SIDECAR_LAYOUT   # read by the spec
# SIDECAR_FLAVOUR=mas (the Mac App Store build only, with SIDECAR_LAYOUT=onedir; unset = default, every other build): the spec leaves
# the installers, the LibreOffice driver and the legacy control-plane pages out and adds the Store runtime hook (see the spec).
SIDECAR_FLAVOUR="${SIDECAR_FLAVOUR:-default}"
case "$SIDECAR_FLAVOUR" in default) ;; mas) [ "$SIDECAR_LAYOUT" = onedir ] || { echo "SIDECAR_FLAVOUR=mas needs SIDECAR_LAYOUT=onedir"; exit 1; } ;;
  *) echo "SIDECAR_FLAVOUR must be default or mas, not '$SIDECAR_FLAVOUR'"; exit 1 ;; esac
export SIDECAR_FLAVOUR  # read by the spec
[ -d "$WH" ] || { echo "wheelhouse missing — run packaging/build-wheelhouse.sh first"; exit 1; }
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
echo "== freeze venv: CPython $PYTHON_VERSION, pip $PIP_VERSION (hash-locked) =="
uv venv --python "$PYTHON_VERSION" "$TMP/freeze" >/dev/null
FPY="$(venv_py "$TMP/freeze")"; FBIN="$(venv_bin "$TMP/freeze")"
assert_python "$FPY"
uv pip install --python "$FPY" --require-hashes --no-deps -r "$LOCKS/pip.lock" >/dev/null
( cd "$WH" && "$FPY" -I - <<'PY'
import hashlib, pathlib, sys
want = dict(l.split("  ", 1)[::-1] for l in pathlib.Path("WHEELS.sha256").read_text().split("\n") if l)
have = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in pathlib.Path(".").glob("*.whl")}
if want != have:
    sys.exit("wheelhouse changed since build-wheelhouse.sh wrote WHEELS.sha256: " + str(sorted(set(want.items()) ^ set(have.items()))[:4]))
print("   wheelhouse hashes match WHEELS.sha256 (%d wheels)" % len(have))
PY
)


echo "== install the shipped set OFFLINE: third-party by hash, first-party from the wheelhouse =="
"$FPY" -m pip install --quiet --no-index --find-links "$WH" --require-hashes --no-deps -r "$(effective_lock)"
first_party_wheels "$FPY" "$WH"
# shellcheck disable=SC2086
"$FPY" -m pip install --quiet --no-index --find-links "$WH" --no-deps $FIRST
"$FPY" -m pip check

# A fault-injection TEST build (the installed-app harness only): REDEVOPS_TEST_FAULT_BUILD=1 at BUILD time adds the module that switches on
# agentic_os/knowledge/test_faults.py. No release workflow sets it; without it the module does not exist and nothing can switch faults on.
if [ "${REDEVOPS_TEST_FAULT_BUILD:-}" = "1" ]; then
    "$FPY" -I -c 'import pathlib, agentic_os.knowledge as k; pathlib.Path(k.__file__).with_name("_test_build.py").write_text("ENABLED = True\n")'
    echo "   WARNING: fault-injection TEST build (agentic_os/knowledge/_test_build.py); never ship this binary"
fi

echo "== install PyInstaller $PYINSTALLER_VERSION + dependencies (build tool; hash-locked, from the index) =="
"$FPY" -m pip install --quiet --require-hashes --no-deps -r "$LOCKS/build-tools-$OS.lock"
"$FBIN/pyinstaller" --version | strip_cr | grep -qx "$PYINSTALLER_VERSION" || { echo "pyinstaller is not $PYINSTALLER_VERSION"; exit 1; }

echo "== freeze =="
# SOURCE_DATE_EPOCH (commit time) and PYTHONHASHSEED are the knobs PyInstaller documents for
# reproducible output; the result is still compared, not assumed (verify-reproducible.sh).
export SOURCE_DATE_EPOCH="$(git -C "$ROOT" show -s --format=%ct HEAD 2>/dev/null || echo 315532800)"
export PYTHONHASHSEED=1
cd "$PK"
DISTPATH="$PK/dist"
# onedir: its own dist subdirectory, so the COLLECT directory never collides with (or is mistaken for) the onefile executable
[ "$SIDECAR_LAYOUT" = onedir ] && DISTPATH="$PK/dist/onedir"
"$FBIN/pyinstaller" --clean --noconfirm \
    --distpath "$DISTPATH" --workpath "$PK/build" \
    redevops-sidecar.spec

BIN="$DISTPATH/redevops-sidecar"
ONEDIR_ARTIFACTS=()
if [ "$SIDECAR_LAYOUT" = onedir ]; then
  ONEDIR_ARTIFACTS+=(--artifact "sidecar_onedir=$BIN")
  [ "$OS" = macos ] && ONEDIR_ARTIFACTS+=(--artifact "sidecar_onedir_bundle_layout=$DISTPATH/redevops-sidecar.app")
  BIN="$BIN/redevops-sidecar"   # the executable inside the COLLECT directory
fi
[ -f "$BIN.exe" ] && BIN="$BIN.exe"
echo "built ($SIDECAR_LAYOUT, flavour $SIDECAR_FLAVOUR): $BIN"
# Record which Licenses folder (if any) this binary embeds, so build-launcher.sh can refuse a sidecar whose
# embedded notices differ from the folder the launcher bundle will carry (pass 1 embeds none, pass 2 embeds them).
rm -f "$PK/dist/sidecar-licenses.sha256"
if [ -n "${REDEVOPS_LICENSES_DIR:-}" ]; then
  "$FPY" -I -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1]+"/LICENSES-MANIFEST.json","rb").read()).hexdigest())' \
      "$REDEVOPS_LICENSES_DIR" > "$PK/dist/sidecar-licenses.sha256"
  echo "sidecar embeds Licenses (LICENSES-MANIFEST.json sha256 $(cat "$PK/dist/sidecar-licenses.sha256"))"
fi
"$FPY" -m pip freeze --all > "$PK/dist/freeze-venv-pip-freeze.txt"
# the freeze venv is deleted on exit: keep its distribution inventory for the SBOM step (packaging/build-sbom.sh)
"$FPY" -I "$PK/sbom/inventory.py" --dump > "$PK/dist/inventory-env.json"
"$FPY" -I "$PK/tools/build_manifest.py" --root "$ROOT" --out "$PK/dist/build-manifest.json" --stage sidecar --record-python \
    --artifact "sidecar=$BIN" ${ONEDIR_ARTIFACTS[@]+"${ONEDIR_ARTIFACTS[@]}"} --wheelhouse "$WH" --cmd 'uv="uv --version"' --duration "sidecar=$(( $(now) - T0 ))"
echo "== smoke test: the frozen binary imports + shows the bootstrap report =="
# exit code is the device verdict; we only assert it runs. Scrubbed environment: the report must not touch
# (or print) credentials of the build host.
scrubbed_run "$TMP" "$BIN" bootstrap || true
