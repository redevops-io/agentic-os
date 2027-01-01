#!/usr/bin/env bash
# The integrated journey on Linux, in a Lima VM on a Mac (Apple silicon: arm64 Ubuntu), one command:
#
#   packaging/acceptance/integrated_journey/run_linux_lima.sh --deb <app_arm64.deb> --out <new dir on the Mac> [--vm NAME] [--snap <app.snap>]
#                                                             [--model host-mlx|builtin] [--keep-vm] [-- <journey.py args>]
#
# What it does: starts the VM (an existing one by --vm, default "isuite-f", created from Lima's ubuntu-24.04 template when missing),
# copies THIS checkout (git archive of HEAD; only when the checkout is not its commit, also the working tree's TRACKED files under
# packaging/acceptance/integrated_journey and deploy/apps, never an ignored or untracked one: checkout_state.sh) and the installer
# into it, with the commit and whether the checkout differs from it, a tracked change or an untracked file (JOURNEY_REPO_COMMIT,
# JOURNEY_REPO_DIRTY, with JOURNEY_REPO_FROM_ARCHIVE=1: the archive is not a git checkout, and a run from changed files cannot qualify), prepares Docker, Python and Playwright's Chromium there, and runs journey.py --platform linux-deb (or linux-snap)
# inside the VM. The model: by default (host-mlx) the small model already on this Mac is served by model_server.py on the Mac's
# loopback and forwarded into the VM's loopback over the VM's own ssh (-R), so the app in the VM talks to 127.0.0.1 only; --model
# builtin uses the minimal server inside the VM instead (journey.json says which). The evidence is copied back to --out.
# Nothing on the Mac is changed but the VM and --out; the VM is stopped at the end unless --keep-vm.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
EXTRA=()
VM="isuite-f"; DEB=""; SNAP=""; OUT=""; MODEL="host-mlx"; KEEP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --deb) DEB="$2"; shift 2 ;;
    --snap) SNAP="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    --vm) VM="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --keep-vm) KEEP=1; shift ;;
    --) shift; EXTRA=("$@"); break ;;                       # the rest goes to journey.py as is (for example --suite-build)
    *) echo "unknown argument $1" >&2; exit 2 ;;
  esac
done
[ -n "$OUT" ] && { [ -n "$DEB" ] || [ -n "$SNAP" ]; } || { echo "usage: $0 --deb FILE|--snap FILE --out DIR [--vm NAME] [--model host-mlx|builtin] [--keep-vm]" >&2; exit 2; }
[ ! -e "$OUT" ] || [ -z "$(ls -A "$OUT")" ] || { echo "$OUT is not empty: use a new directory" >&2; exit 2; }
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"
if [ -n "$DEB" ]; then PLATFORM=linux-deb; PKG="$DEB"; else PLATFORM=linux-snap; PKG="$SNAP"; fi
PKGNAME="$(basename "$PKG" | LC_ALL=C tr -c 'A-Za-z0-9._\n-' '_')"   # the VM-side name goes through ssh and sg: no spaces or quotes

# grep reads the whole list (no -q): grep -q stops at the first match and limactl, still writing, then dies of SIGPIPE, which pipefail
# turns into "no such VM" about one run in four, and limactl create then fails on the VM that exists
if ! limactl list -q 2>/dev/null | grep -x "$VM" >/dev/null; then
  limactl create --name "$VM" --cpus 8 --memory 24 --disk 120 --vm-type vz --tty=false template://ubuntu-24.04 >"$OUT/lima-create.log" 2>&1
fi
limactl start "$VM" --tty=false >"$OUT/lima-start.log" 2>&1 || true
SH() { limactl shell "$VM" -- "$@"; }

# the checkout and the installer, into the VM (no host mount: the VM sees nothing of the Mac but what is copied)
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"; [ -n "${MPID:-}" ] && kill "$MPID" 2>/dev/null; [ -n "${TPID:-}" ] && kill "$TPID" 2>/dev/null; [ "$KEEP" = 1 ] || limactl stop "$VM" >/dev/null 2>&1 || true' EXIT
git -C "$REPO" archive --format=tar HEAD > "$STAGE/repo.tar"
COMMIT="$(git -C "$REPO" rev-parse HEAD)"
DIRTY="$(bash "$HERE/checkout_state.sh" dirty "$REPO")"
bash "$HERE/checkout_state.sh" overlay "$REPO" > "$STAGE/overlay.list"     # fails (and so does this script) on a state folder or keys file
if [ "$DIRTY" = 1 ]; then                                  # a clean checkout is exactly the archive: nothing else goes into the VM
  COPYFILE_DISABLE=1 tar --no-xattrs -C "$REPO" --null -T "$STAGE/overlay.list" -cf "$STAGE/overlay.tar" 2>/dev/null \
    || COPYFILE_DISABLE=1 tar -C "$REPO" --null -T "$STAGE/overlay.list" -cf "$STAGE/overlay.tar"
else
  tar -cf "$STAGE/overlay.tar" -T /dev/null
fi
SH bash -c 'rm -rf ~/isj && mkdir -p ~/isj/repo ~/isj/pkg'
limactl copy "$STAGE/repo.tar" "$VM:isj/repo.tar"
limactl copy "$STAGE/overlay.tar" "$VM:isj/overlay.tar"
limactl copy "$PKG" "$VM:isj/pkg/$PKGNAME"
SH bash -c 'cd ~/isj/repo && tar xf ../repo.tar && tar xf ../overlay.tar 2>/dev/null'

# Docker, Python, Playwright's Chromium (the VM's own packages; nothing from the Mac)
SH bash -c 'set -e; export DEBIAN_FRONTEND=noninteractive
  command -v python3 >/dev/null && python3 -c "import venv, ensurepip" 2>/dev/null || { sudo -n apt-get update -qq && sudo -n apt-get install -y -qq python3-venv >/dev/null; }
  if ! command -v docker >/dev/null; then sudo -n apt-get update -qq && sudo -n apt-get install -y -qq docker.io docker-compose-v2 >/dev/null; fi
  getent group docker >/dev/null || sudo -n groupadd --system docker
  id -nG | grep -qw docker || sudo -n usermod -aG docker "$USER"
  if systemctl list-unit-files docker.service >/dev/null 2>&1 && systemctl list-unit-files docker.service | grep -q docker.service; then sudo -n systemctl start docker
  elif snap list docker >/dev/null 2>&1; then sudo -n snap restart docker >/dev/null; sleep 5; fi
  sg docker -c "docker info --format {{.ServerVersion}}"
  [ -x ~/isj-venv/bin/python ] || { python3 -m venv ~/isj-venv && ~/isj-venv/bin/pip -q install playwright==1.56.0 && sudo -n ~/isj-venv/bin/playwright install-deps chromium >/dev/null && ~/isj-venv/bin/playwright install chromium >/dev/null; }' > "$OUT/vm-prepare.log" 2>&1

MODEL_ARGS=(--model-server builtin)
if [ "$MODEL" = host-mlx ]; then
  # the small model on this Mac, behind its own recording front, forwarded into the VM's loopback over the VM's ssh
  python3 "$HERE/model_server.py" --kind mlx --model-path "$(ls -d "$HOME"/.cache/huggingface/hub/models--Qwen--Qwen2.5-0.5B-Instruct/snapshots/* | head -1)" \
    --alias qwen2.5-0.5b-instruct --out "$OUT/host-model" > "$OUT/host-model.json" < <(sleep 86400) 2>"$OUT/host-model.err" & MPID=$!
  for _ in $(seq 1 120); do [ -s "$OUT/host-model.json" ] && break; sleep 1; done
  HPORT="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["url"].split(":")[2].split("/")[0])' "$OUT/host-model.json")"
  SSHCFG="$HOME/.lima/$VM/ssh.config"
  ssh -F "$SSHCFG" -N -o ExitOnForwardFailure=yes -R "127.0.0.1:$HPORT:127.0.0.1:$HPORT" "lima-$VM" & TPID=$!
  sleep 3
  MODEL_ARGS=(--model-server url --model-path "http://127.0.0.1:$HPORT/v1")
fi

set +e
SH bash -lc "cd ~/isj/repo && sg docker -c 'JOURNEY_REPO_FROM_ARCHIVE=1 JOURNEY_REPO_COMMIT=$COMMIT JOURNEY_REPO_DIRTY=$DIRTY ~/isj-venv/bin/python packaging/acceptance/integrated_journey/journey.py --platform $PLATFORM --installer ~/isj/pkg/$PKGNAME --out ~/isj/out ${MODEL_ARGS[*]} ${EXTRA[*]:-}'" 2>&1 | tee "$OUT/journey.console.txt"
RC=${PIPESTATUS[0]}
set -e
SH bash -c 'cd ~/isj && tar cf out.tar out' && limactl copy "$VM:isj/out.tar" "$STAGE/out.tar" && tar -C "$OUT" --strip-components=1 -xf "$STAGE/out.tar"
echo "evidence: $OUT/journey.json (exit $RC)"
exit "$RC"
