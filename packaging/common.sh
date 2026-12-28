#!/usr/bin/env bash
# Shared helpers for the packaging scripts (sourced, not executed). Bash 3.2 / git-bash safe.
# Provides: ROOT, PK, OS (macos|windows|linux), ARCH (windows only; empty elsewhere - unused by any
# existing script, added only for the windows-arm64 cryptography source-build carve-out in
# build-wheelhouse.sh), the pinned versions from toolchain.env, venv_bin, and assert_python (the
# interpreter must be exactly PYTHON_VERSION).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PK="$ROOT/packaging"
set -a; . "$PK/toolchain.env"; set +a
case "$(uname -s)" in
  Darwin) OS=macos ;;
  MINGW*|MSYS*|CYGWIN*) OS=windows ;;
  Linux) OS=linux ;;
  *) echo "unsupported OS $(uname -s)"; exit 1 ;;
esac
# git-bash's uname -m does not reliably report the real CPU on Windows: Git for Windows ships bash.exe
# as an x86-64 binary, which Windows runs under its x64-on-arm64 emulation layer on an ARM64 host —
# so PROCESSOR_ARCHITECTURE inside THAT process reports AMD64 (its own emulated identity), not the
# real host (confirmed empirically on windows-11-arm: `uname -m` -> x86_64, PROCESSOR_ARCHITECTURE ->
# AMD64, while RUNNER_ARCH, set by the Actions runner itself before launching any shell, correctly
# says ARM64). Prefer RUNNER_ARCH; fall back to PROCESSOR_ARCHITECTURE only outside Actions.
ARCH=""
if [ "$OS" = windows ]; then
  case "${RUNNER_ARCH:-}" in
    ARM64) ARCH=arm64 ;;
    X64) ARCH=amd64 ;;
    *)
      case "${PROCESSOR_ARCHITECTURE:-}" in
        ARM64) ARCH=arm64 ;;
        AMD64|x86|IA64) ARCH=amd64 ;;
        *) ARCH="" ;;
      esac
      ;;
  esac
fi
LOCKS="$PK/locks"
# effective_lock: the requirements-$OS.lock to use for a hash-checked install from the wheelhouse.
# Normally that's just locks/requirements-$OS.lock. But build-wheelhouse.sh's windows-arm64 carve-out
# (cryptography has no win_arm64 wheel on PyPI, so it's built from source) writes a wheelhouse-relative
# copy with that one package's hash corrected to the wheel actually in the wheelhouse — every OTHER
# script that re-installs the shipped set (build-sidecar.sh, build-notices.sh) must use that corrected
# copy too, or pip's hash check fails against the original win_amd64-wheel hash. The override lives
# inside $PK/wheelhouse (wiped and rewritten every time build-wheelhouse.sh runs, so it can't go stale
# across CI runs) rather than a $TMP of build-wheelhouse.sh's own, which is deleted before these other
# scripts, in separate `run:` steps, ever get to read it.
effective_lock() { local f="$PK/wheelhouse/requirements-$OS.lock.effective"; [ -f "$f" ] && echo "$f" || echo "$LOCKS/requirements-$OS.lock"; }
# uv venv puts executables in bin/ on POSIX and Scripts/ on Windows git-bash.
venv_bin() { if [ -d "$1/bin" ]; then echo "$1/bin"; else echo "$1/Scripts"; fi; }
# On Windows git-bash `[ -x "$b/python" ]` is TRUE for an existing python.exe (MSYS resolves the missing .exe), so testing the bare name
# first returned "<venv>/Scripts/python", a path the native uv.exe cannot find ("No virtual environment or system Python installation
# found", build-wheelhouse.sh 2026-11-05 on Windows Server 2022). Test the real file name first.
venv_py()  { local b; b="$(venv_bin "$1")"; if [ -f "$b/python.exe" ]; then echo "$b/python.exe"; else echo "$b/python"; fi; }
# Windows (git-bash): a native Windows program writes text with CRLF line ends EVEN INTO A PIPE (Python's print() included),
# and bash's $(...) strips only the "\n", so a captured version string or path would end in "\r" and compare unequal / name a
# directory that does not exist. Pipe every captured native-program output that is compared or used as a path through strip_cr.
strip_cr() { tr -d '\r'; }
# The target triple the Rust build produces on this machine: rustc's host (build-launcher.sh and stage-sidecar.sh build and name with
# it). The notices and the SBOM resolve the crate graph for it and find the staged helper by it, so an arm64 Linux or arm64 Windows
# build is described as what it is (review H-1), never as a fixed per-OS triple. Fails when rustc gives none.
host_triple() {
  local t; t="$(rustc -Vv | sed -n 's/^host: //p' | strip_cr)"
  [ -n "$t" ] || { echo "ERROR: rustc -Vv names no host triple" >&2; return 1; }
  echo "$t"
}
# Windows (git-bash): some scripts under packaging/ call a bare `python3` (packaging/notices/build-licenses.sh). A Windows
# CPython installation provides `python`, and `python3` may be missing or be the Microsoft Store alias stub. When no working
# python3 exists, put a one-line wrapper named python3 in front of PATH (inherited by every child script).
if [ "$OS" = windows ] && ! python3 -c 'import sys' >/dev/null 2>&1; then
  mkdir -p "$PK/dist/.pyshim"
  printf '#!/usr/bin/env bash\nexec python "$@"\n' > "$PK/dist/.pyshim/python3"
  chmod +x "$PK/dist/.pyshim/python3"
  PATH="$PK/dist/.pyshim:$PATH"; export PATH
fi
# The interpreter must be EXACTLY the pinned CPython. (uv matches "3.12.10" exactly; this re-checks.)
assert_python() {
  local got; got="$("$1" -c 'import platform;print(platform.python_version())' | strip_cr)"
  [ "$got" = "$PYTHON_VERSION" ] || { echo "ERROR: interpreter is $got, pinned CPython is $PYTHON_VERSION"; exit 1; }
}
# Run a command with a SCRUBBED environment (nothing of the build host's environment reaches a frozen binary under test).
#   scrubbed_run <scratch dir> <command> [args...]
# Windows needs more than HOME/TMPDIR: the frozen exe extracts into %TEMP% (else the Windows directory), and Winsock/crypto
# need SYSTEMROOT. The values handed to a native program must be Windows paths (cygpath -w), not git-bash /tmp/... paths.
scrubbed_run() {
  local t="$1"; shift
  if [ "$OS" = windows ]; then
    local w; w="$(cygpath -w "$t" | strip_cr)"
    env -i PATH="$PATH" HOME="$t" TMPDIR="$t" TEMP="$w" TMP="$w" USERPROFILE="$w" LOCALAPPDATA="$w" APPDATA="$w" \
        SYSTEMROOT="${SYSTEMROOT:-${SystemRoot:-C:\\Windows}}" "$@"
  else
    env -i PATH="$PATH" HOME="$t" TMPDIR="$t" "$@"
  fi
}
now() { date +%s; }
# identity KEY: one field of the R0-prime identity (packaging/identity.json via packaging/tools/identity.py), e.g.
# `identity main_binary_name`, `identity app_bundle`, `identity dmg_macos_arm64`. Standard-library python, no side effect.
identity() { "$(command -v python3 || command -v python)" -I "$PK/tools/identity.py" get "$1" | tr -d '\r'; }
# first_party_wheels PYTHON WHEELHOUSE -> sets FIRST to the newline-separated paths of the first-party wheels.
# The list comes from packaging/git-pins.json (+ agentic-os) via packaging/tools/first_party.py, never from a hand-written
# glob (D-NEW-1). Stops the calling script, with the tool's message, when a pin has no wheel or a wheel has no pin.
first_party_wheels() {
  local out w
  out="$("$1" -I "$PK/tools/first_party.py" wheels --wheelhouse "$2" --lock "$LOCKS/requirements-$OS.lock" | strip_cr)" \
    || { echo "ERROR: the wheelhouse $2 does not match packaging/git-pins.json and the lock for $OS (see above)" >&2; exit 1; }
  FIRST=""
  while IFS= read -r w; do
    if [ -n "$w" ]; then FIRST="${FIRST:+$FIRST$'\n'}$2/$w"; fi
  done <<< "$out"
  [ -n "$FIRST" ] || { echo "ERROR: no first-party wheels found in $2" >&2; exit 1; }
}
