#!/bin/bash
# REAL-SERVICE tier for VibeXGen phase 1: the operator image, a real Postiz and a real Twenty in throwaway containers, then workflow W3 (and W1 for the lead) driven against them.
#
#   packaging/acceptance/real_services/run_vx.sh [all|up|run|down]        (default: all)
#
# DOCKER SAFETY: everything this script starts belongs to compose project `aosvx` and network `aosvx_net`, publishes only on 127.0.0.1 ports >= 18800 that are free when it
# starts, and is removed only through `docker compose -p aosvx ... down -v` and `docker network rm aosvx_net`. Nothing else is stopped, removed, restarted, entered or
# inspected for change; the containers of other projects are recorded before and after and compared. No social network is contacted: Postiz has no provider credentials.
#
# Environment: VX_AOS (a checkout of agentic-os to take the pinned commit from), VX_IMAGE (the operator image, built with the VibeXGen repo's deploy/build-operator-image.sh),
# VX_FFMPEG_DIR (a directory with the person's own ffmpeg), REAL_PYTHON, REAL_RC (a runtime-contracts checkout with the integration contracts), REAL_EVIDENCE_DIR.
set -u
WHAT="${1:-all}"
HERE="$(cd "$(dirname "$0")" && pwd)"; WT="$(cd "$HERE/../../.." && pwd)"
PY="${REAL_PYTHON:?set REAL_PYTHON to a python with the agentic-os test dependencies}"
RC="${REAL_RC:?set REAL_RC to a runtime-contracts checkout that has the integration contracts}"
Q="${VX_QUAL_DIR:-$HOME/.cache/aosvx}"      # where the throwaway state and the evidence go (the ffmpeg directory and the library are under it unless VX_FFMPEG_DIR / VX_LIBRARY_DIR say otherwise)
IMAGE="${VX_IMAGE:-vibexgen-operator:p1-dev}"
FFDIR="${VX_FFMPEG_DIR:?set VX_FFMPEG_DIR to a directory holding your own Linux ffmpeg (with drawtext and an H.264 encoder); none is bundled}"
LIBDIR="${VX_LIBRARY_DIR:?set VX_LIBRARY_DIR to a directory with library.json and the footage it names}"
OUTROOT="${REAL_EVIDENCE_DIR:-$Q/evidence/real-services}"
SCR="${VX_STATE_DIR:-$Q/.state}"
export AOSREAL_PROJECT=aosvx AOSREAL_STATE="$SCR"
STAMP="${VX_STAMP:-$(date +%Y%m%d-%H%M%S)}"; EV="$OUTROOT/run-$STAMP"
say() { echo "[vx-real] $*"; }
rnd() { openssl rand -hex "${1:-16}"; }
snapshot() { docker ps -aq | while read -r id; do docker inspect --format '{{.Id}} {{.Name}} {{.Config.Image}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Status}}' "$id" 2>/dev/null; done | grep -v ' /aosvx-' | sort; }
free_ports() { "$PY" - "$@" <<'PYEOF'
import socket, sys
want, skip, out = int(sys.argv[1]), set(), []
for p in range(18800, 18900):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", p)); s.close()
    except OSError:
        continue
    out.append(p)
    if len(out) == want: break
print(" ".join(map(str, out)))
PYEOF
}
compose() { docker compose -p aosvx --env-file "$SCR/env" -f "$HERE/compose.vx.yml" "$@"; }

up() {
  mkdir -p "$EV" "$SCR"; chmod 700 "$SCR"
  docker info >/dev/null 2>&1 || { say "docker is not available"; exit 2; }
  snapshot > "$EV/docker_others_before.txt"
  docker ps --format '{{.Names}}\t{{.Image}}\t{{.Ports}}\t{{.Status}}' | grep -v '^aosvx-' | sort > "$EV/docker_ps_before.txt"
  if docker network inspect aosvx_net >/dev/null 2>&1; then say "network aosvx_net already exists: not mine to reuse; remove it first"; exit 2; fi
  docker network create --label aosvx=1 aosvx_net >/dev/null || exit 2
  read -r P1 P2 P3 <<<"$(free_ports 3)"
  mkdir -p "$SCR/policy"; chmod 755 "$SCR/policy"
  cat > "$SCR/policy/policy.json" <<'JSON'
{"name": "vibexgen-qualification", "reason": "the real-service run is not production and has no owner envelope for the operator", "allow": ["visual.generate"]}
JSON
  cat > "$SCR/env" <<EOT
AOSVX_PG_PASSWORD=$(rnd 12)
AOSVX_APP_SECRET=$(rnd 32)
AOSVX_PZ_PASSWORD=$(rnd 12)
AOSVX_PZ_JWT=$(rnd 32)
AOSVX_TWENTY_PORT=$P1
AOSVX_POSTIZ_PORT=$P2
AOSVX_OPERATOR_PORT=$P3
AOSVX_HERE=$HERE
AOSVX_OPERATOR_IMAGE=$IMAGE
AOSVX_FFMPEG_DIR=$FFDIR
AOSVX_LIBRARY_DIR=$LIBDIR
AOSVX_POLICY_DIR=$SCR/policy
AOSVX_APPROVAL_SECRET=$(rnd 24)
AOSVX_CONTROL_TOKEN=$(rnd 24)
AOSVX_DOWNLOAD_TOKEN=$(rnd 24)
EOT
  chmod 600 "$SCR/env"
  say "ports: twenty $P1, postiz $P2, operator $P3 (all 127.0.0.1)"
  # The shared Docker VM has 8 GB: Twenty is set up first and stopped, then Postiz (with Temporal and Elasticsearch) is started; the harness runs them one after the other.
  compose up -d tw-db tw-redis tw-server tw-worker model operator >"$EV/up.log" 2>&1 || { say "compose up failed"; tail -8 "$EV/up.log"; exit 1; }
  for i in $(seq 1 120); do curl -fs "http://127.0.0.1:$P1/healthz" >/dev/null 2>&1 && break; sleep 3; done
  curl -fs "http://127.0.0.1:$P1/healthz" >/dev/null 2>&1 || { say "Twenty did not become healthy"; exit 1; }
  for i in $(seq 1 120); do curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$P3/health" 2>/dev/null | grep -q 200 && break; sleep 2; done
  say "twenty, operator up"
  TWENTY_BASE="http://127.0.0.1:$P1" TWENTY_PORT=$P1 TWENTY_IMAGE="twentycrm/twenty:v2.54.0" TWENTY_SERVICES=tw-server,tw-worker,tw-db,tw-redis "$PY" "$HERE/twenty_setup.py" "$SCR/twenty.json" >"$EV/twenty_setup.json" || { say "twenty setup failed"; exit 1; }
  compose stop tw-worker tw-server tw-redis tw-db >>"$EV/up.log" 2>&1
  compose up -d pz-db pz-redis pz-es >>"$EV/up.log" 2>&1
  for i in $(seq 1 90); do docker exec aosvx-pz-es-1 curl -fs localhost:9200 >/dev/null 2>&1 && break; sleep 3; done
  compose up -d temporal >>"$EV/up.log" 2>&1
  for i in $(seq 1 90); do docker logs aosvx-temporal-1 2>&1 | grep -q 'Started physicalTaskQueueManager' && break; sleep 3; done
  sleep 10
  compose up -d postiz >>"$EV/up.log" 2>&1
  for i in $(seq 1 100); do curl -s -m 5 "http://127.0.0.1:$P2/api/auth/can-register" | grep -q register && break; sleep 4; done
  curl -s -m 5 "http://127.0.0.1:$P2/api/auth/can-register" | grep -q register || { say "Postiz did not become healthy"; exit 1; }
  PZ_PORT=$P2 "$PY" "$HERE/vx_setup_postiz.py" "$SCR/postiz.json" >"$EV/postiz_setup.json" || { say "postiz setup failed"; exit 1; }
  "$PY" - "$SCR" "$P3" <<'PYEOF'
import json, os, sys
scr, port = sys.argv[1], sys.argv[2]
env = dict(l.split("=", 1) for l in open(os.path.join(scr, "env")).read().split("\n") if "=" in l)
fd = os.open(os.path.join(scr, "operator.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"url": f"http://127.0.0.1:{port}", "control": env["AOSVX_CONTROL_TOKEN"], "download": env["AOSVX_DOWNLOAD_TOKEN"], "approval_secret": env["AOSVX_APPROVAL_SECRET"], "container": "aosvx-operator-1", "image": env["AOSVX_OPERATOR_IMAGE"]}, f)
PYEOF
  say "up"
}

run() {
  mkdir -p "$EV"
  ( cd "$WT" && PYTHONPATH="$WT:$RC" AGENTIC_OS_PROFILE=development AOSREAL_EVIDENCE="$EV" "$PY" -W ignore "$HERE/real_w3.py" "$EV/w3.json" ) 2>&1 | tee "$EV/real_w3.log"
}

down() {
  mkdir -p "$EV"
  say "teardown (project aosvx only)"
  [ -f "$SCR/env" ] && compose down -v >"$EV/teardown.log" 2>&1
  docker network rm aosvx_net >>"$EV/teardown.log" 2>&1
  snapshot > "$EV/docker_others_after.txt"
  if [ -f "$EV/docker_others_before.txt" ] && diff -q "$EV/docker_others_before.txt" "$EV/docker_others_after.txt" >/dev/null; then echo unchanged > "$EV/docker_others_verdict.txt"; say "other sessions' containers: UNCHANGED ($(wc -l < "$EV/docker_others_before.txt") compared: id, name, image, started-at, restarts, state)"
  else echo DIFFERS > "$EV/docker_others_verdict.txt"; diff "$EV/docker_others_before.txt" "$EV/docker_others_after.txt" > "$EV/docker_others_diff.txt"; say "OTHER CONTAINERS DIFFER: see $EV/docker_others_diff.txt"; fi
  echo "$(docker ps -aq --filter label=com.docker.compose.project=aosvx | wc -l | tr -d ' ') containers, $(docker volume ls -q --filter label=com.docker.compose.project=aosvx | wc -l | tr -d ' ') volumes, $(docker network ls -q --filter name=aosvx_net | wc -l | tr -d ' ') networks" > "$EV/leftover_after_teardown.txt"
  say "left over: $(cat "$EV/leftover_after_teardown.txt")"
  [ "${KEEP_STATE:-0}" = 1 ] || rm -rf -- "$SCR"
}

case "$WHAT" in
  up) up ;;
  run) run ;;
  down) down ;;
  all) trap down EXIT; up && run ;;
  *) echo "usage: $0 [all|up|run|down]"; exit 2 ;;
esac
