#!/bin/bash
# Make an offline wheelhouse for linux/amd64 + CPython 3.12 from a source tree. Needs network (PyPI and the git-pinned contract
# repositories); the lab host does not. No Docker is involved.
#   make_wheelhouse.sh <source tree> <out dir>
# The versions are whatever a clean `pip install '<tree>[projects,mcp]'` resolves today, frozen into constraints.txt, so the same
# versions are recorded and reproducible from the wheelhouse alone. Compiled dependencies are taken as binary wheels only: a
# source build would run build scripts of third-party packages.
set -euo pipefail
SRC="${1:?source tree}"; OUT="${2:?out dir}"
PY="${PYTHON:-python3.12}"
mkdir -p "$OUT" && chmod 700 "$OUT"
VENV="$(mktemp -d)"; trap 'rm -rf "$VENV"' EXIT
"$PY" -m venv "$VENV"
PIP_NO_CACHE_DIR=1 "$VENV/bin/pip" install -q "$SRC[projects,mcp]"
"$VENV/bin/pip" freeze | grep -v -E '^(agentic-os|agentic_os)' | grep -v ' @ ' > "$OUT/constraints.txt"
"$VENV/bin/pip" freeze | grep ' @ ' | grep -v -E '^(agentic-os|agentic_os)' > "$OUT/git-deps.txt" || true
PIP_NO_CACHE_DIR=1 "$VENV/bin/pip" download --no-deps --only-binary=:all: --implementation cp --python-version 3.12 --abi cp312 \
  --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux_2_28_x86_64 --platform manylinux_2_34_x86_64 \
  --platform any -r "$OUT/constraints.txt" -d "$OUT" >/dev/null
while read -r line; do
  PIP_NO_CACHE_DIR=1 "$VENV/bin/pip" wheel -q --no-deps -w "$OUT" "${line#*@ }"      # pinned to the commit that was resolved
done < "$OUT/git-deps.txt"
PIP_NO_CACHE_DIR=1 "$VENV/bin/pip" wheel -q --no-deps -w "$OUT" "$SRC"
( cd "$OUT" && shasum -a 256 *.whl | sort -k2 > SHA256SUMS )
echo "wheels: $(ls "$OUT"/*.whl | wc -l)"
