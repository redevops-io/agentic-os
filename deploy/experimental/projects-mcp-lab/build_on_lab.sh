#!/bin/bash
# Build the EXPERIMENTAL Projects+MCP image on the lab host's own Docker daemon, with no network on that host.
#
#   LAB_SSH='ssh -p 22 lab@lab-host'  LAB_SCP='scp -P 22'  LAB_DEST='lab@lab-host'  \
#   PYTHON_BASE='python:3.12-slim'     # a linux/amd64 base already loaded into the lab daemon, pinned by the digest you recorded
#   ./build_on_lab.sh <commit-ish> <work dir>
#
# 1. export the commit with `git archive` (a clean tree: no .git, no untracked file, no local .env or evidence can land in the image)
# 2. on THIS host (network open): build a clean venv from that tree, record its exact versions, and make a wheelhouse of linux x86_64
#    binary wheels plus the application wheel (make_wheelhouse.sh)
# 3. copy Dockerfile + wheelhouse to the lab host and `docker build --network none` there
# 4. print the image id, the source commit, the dependency freeze digest; `docker save` is the only way the image leaves that daemon
#
# Nothing here pushes anything. The tag is rails-projects-mcp-lab:exp-<12 characters of the commit>.
set -euo pipefail
COMMIT_ISH="${1:?commit-ish}"; WORK="${2:?work dir}"
: "${LAB_SSH:?}" "${LAB_SCP:?}" "${LAB_DEST:?}" "${PYTHON_BASE:?}"
HERE="$(cd "$(dirname "$0")" && pwd)"
COMMIT="$(git rev-parse --verify "${COMMIT_ISH}^{commit}")"
TAG="rails-projects-mcp-lab:exp-${COMMIT:0:12}"
mkdir -p "$WORK" && chmod 700 "$WORK"
rm -rf "$WORK/src" "$WORK/ctx" && mkdir -p "$WORK/src" "$WORK/ctx"
git archive "$COMMIT" | tar -x -C "$WORK/src"
"$HERE/make_wheelhouse.sh" "$WORK/src" "$WORK/ctx/wheelhouse"
cp "$HERE/Dockerfile" "$WORK/ctx/Dockerfile"
REMOTE_DIR="/tmp/rails-mcp-lab-build-${COMMIT:0:12}"
$LAB_SSH "rm -rf '$REMOTE_DIR' && mkdir -p '$REMOTE_DIR'"
$LAB_SCP -r "$WORK/ctx/." "$LAB_DEST:$REMOTE_DIR/"
$LAB_SSH "cd '$REMOTE_DIR' && docker build --network none --pull=false -f Dockerfile --build-arg PYTHON_BASE='$PYTHON_BASE' \
  --build-arg SOURCE_COMMIT='$COMMIT' -t '$TAG' . && docker image inspect -f 'image id: {{.Id}}' '$TAG' && rm -rf '$REMOTE_DIR'"
echo "source commit: $COMMIT"
echo "dependency freeze sha256: $(shasum -a 256 "$WORK/ctx/wheelhouse/constraints.txt" | cut -d' ' -f1)"
echo "application wheel sha256: $(cd "$WORK/ctx/wheelhouse" && shasum -a 256 agentic_os-*.whl)"
