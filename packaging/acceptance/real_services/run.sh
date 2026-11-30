#!/bin/bash
# REAL-SERVICE tier: run the outbound boundary, workflow W1 and the Chatwoot inbound/outbound path against REAL self-hosted Twenty and Chatwoot
# (throwaway containers, synthetic data), with teardown and evidence JSON.
#
#   packaging/acceptance/real_services/run.sh [twenty|chatwoot|all]        (default: all)
#
# Evidence: ~/qualification/integrations-assessment/real-services/run-<stamp>/ (override with REAL_EVIDENCE_DIR). It lists exactly what ran against a real
# service and what was simulated (the lead source, the message provider). Generated credentials live in a throwaway directory removed at the end.
#
# DOCKER SAFETY: everything this script starts belongs to compose project `aosreal` and network `aosreal_net`, publishes only on 127.0.0.1 ports >= 18700
# that are free when it starts, and is removed only through `docker compose -p aosreal ... down -v` and `docker network rm aosreal_net`. Nothing else is
# stopped, removed, restarted or entered; other projects' containers are recorded before and after and compared.
set -u
WHAT="${1:-all}"
HERE="$(cd "$(dirname "$0")" && pwd)"; WT="$(cd "$HERE/../../.." && pwd)"
PY="${REAL_PYTHON:-/Users/arybach/projects/wt/aos-user-context/.venv/bin/python}"
RC="${REAL_RC:-/Users/arybach/projects/wt/rc-int-i2}"
OUTROOT="${REAL_EVIDENCE_DIR:-$HOME/qualification/integrations-assessment/real-services}"
STAMP="$(date +%Y%m%d-%H%M%S)"; EV="$OUTROOT/run-$STAMP"; mkdir -p "$EV" "$OUTROOT"
SCR="$(mktemp -d "$OUTROOT/.scratch-XXXXXX")"; chmod 700 "$SCR"; export AOSREAL_STATE="$SCR"
RESULT=0; UP_TW=0; UP_CW=0; NET=0; RECV_PID=""
say() { echo "[real-services] $*"; }
rnd() { openssl rand -hex "${1:-16}"; }

snapshot() { # containers that are NOT ours: id, name, image, started-at, restart count, state
  docker ps -aq | while read -r id; do docker inspect --format '{{.Id}} {{.Name}} {{.Config.Image}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Status}}' "$id" 2>/dev/null; done \
    | grep -v ' /aosreal-' | sort
}
free_port() { "$PY" - "$@" <<'PYEOF'
import socket, sys
for p in range(18700, 18800):
    if p in (18765,): continue
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", p)); s.close()
    except OSError:
        continue
    skip = [int(x) for x in sys.argv[1:]]
    if p in skip: continue
    print(p); break
PYEOF
}

teardown() {
  say "teardown"
  [ -n "$RECV_PID" ] && kill "$RECV_PID" 2>/dev/null
  if [ "$UP_TW" = 1 ]; then docker compose -p aosreal --env-file "$SCR/env" -f "$HERE/compose.twenty.yml" down -v >"$EV/teardown_twenty.log" 2>&1; fi
  if [ "$UP_CW" = 1 ]; then docker compose -p aosreal --env-file "$SCR/env" -f "$HERE/compose.chatwoot.yml" down -v >"$EV/teardown_chatwoot.log" 2>&1; fi
  [ "$NET" = 1 ] && docker network rm aosreal_net >>"$EV/teardown_network.log" 2>&1
  snapshot > "$EV/docker_others_after.txt"
  if diff -q "$EV/docker_others_before.txt" "$EV/docker_others_after.txt" >/dev/null; then
    say "other sessions' containers: UNCHANGED ($(wc -l < "$EV/docker_others_before.txt") containers compared: id, name, image, started-at, restarts, state)"; echo "unchanged" > "$EV/docker_others_verdict.txt"
  else
    say "OTHER CONTAINERS DIFFER (see $EV/docker_others_*.txt)"; diff "$EV/docker_others_before.txt" "$EV/docker_others_after.txt" > "$EV/docker_others_diff.txt"; echo "DIFFERS" > "$EV/docker_others_verdict.txt"; RESULT=1
  fi
  left="$(docker ps -aq --filter label=com.docker.compose.project=aosreal | wc -l | tr -d ' ') containers, $(docker volume ls -q --filter label=com.docker.compose.project=aosreal | wc -l | tr -d ' ') volumes, $(docker network ls -q --filter name=aosreal_net | wc -l | tr -d ' ') networks"
  say "left over from project aosreal: $left"; echo "$left" > "$EV/leftover_after_teardown.txt"
  "$PY" -I "$HERE/summarize.py" "$EV" > "$EV/summary.json" 2>"$EV/summarize.err" || RESULT=1       # again, now that the teardown verdicts exist
  [ "${KEEP_SCRATCH:-0}" = 1 ] || rm -rf -- "$SCR"
  say "evidence: $EV"
  exit $RESULT
}
trap teardown EXIT

docker info >/dev/null 2>&1 || { say "docker is not available"; exit 2; }
snapshot > "$EV/docker_others_before.txt"
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Ports}}\t{{.Status}}' | grep -v '^aosreal-' | sort > "$EV/docker_ps_before.txt"
if docker network inspect aosreal_net >/dev/null 2>&1; then say "network aosreal_net already exists: not mine to reuse; remove it first"; exit 2; fi
docker network create --label aosreal=1 aosreal_net >/dev/null && NET=1
TWP="$(free_port)"; CWP="$(free_port "$TWP")"; HOOKP="$(free_port "$TWP" "$CWP")"
cat > "$SCR/env" <<EOT
AOSREAL_PG_PASSWORD=$(rnd 12)
AOSREAL_APP_SECRET=$(rnd 32)
AOSREAL_CW_SECRET=$(rnd 64)
AOSREAL_TWENTY_PORT=$TWP
AOSREAL_CHATWOOT_PORT=$CWP
EOT
chmod 600 "$SCR/env"
say "ports: twenty $TWP, chatwoot $CWP, webhook receiver $HOOKP (all 127.0.0.1)"
export PYTHONPATH="$WT:$RC"; export AGENTIC_OS_PROFILE=development
runpy() { ( cd "$WT" && env -i HOME="$HOME" PATH=/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin LANG=en_US.UTF-8 TMPDIR=/private/tmp PYTHONPATH="$PYTHONPATH" AGENTIC_OS_PROFILE=development \
    AOSREAL_STATE="$SCR" AOSREAL_HOOK_PORT="$HOOKP" AOSREAL_EVIDENCE="$EV" "$PY" -W ignore "$@" ) ; }
wait_http() { for _ in $(seq 1 "$(( $2 / 3 ))"); do [ "$(curl -s -o /dev/null -m 4 -w '%{http_code}' "$1" || true)" = 200 ] && return 0; sleep 3; done; return 1; }
imgs() { docker compose -p aosreal --env-file "$SCR/env" -f "$1" config --images | sort -u | while read -r i; do echo "$i $(docker image inspect --format '{{.Id}}' "$i" 2>/dev/null)"; done; }

if [ "$WHAT" = all ] || [ "$WHAT" = twenty ]; then
  say "starting Twenty (server, worker, postgres, redis)"
  imgs "$HERE/compose.twenty.yml" > "$EV/images_twenty.txt"
  UP_TW=1; docker compose -p aosreal --env-file "$SCR/env" -f "$HERE/compose.twenty.yml" up -d >"$EV/up_twenty.log" 2>&1 || { say "compose up failed"; tail -5 "$EV/up_twenty.log"; RESULT=1; }
  if wait_http "http://127.0.0.1:$TWP/healthz" 420; then
    TW_IMG="$(grep twentycrm "$EV/images_twenty.txt" | head -1 | cut -d' ' -f1)"
    TWENTY_BASE="http://127.0.0.1:$TWP" TWENTY_PORT="$TWP" TWENTY_IMAGE="$TW_IMG" TWENTY_SERVICES="twenty-server,twenty-worker,postgres,redis" \
      "$PY" -I "$HERE/twenty_setup.py" "$SCR/twenty.json" > "$EV/twenty_setup.json" || { say "Twenty set-up failed"; RESULT=1; }
    if [ -f "$SCR/twenty.json" ]; then
      runpy "$HERE/real_twenty.py" "$EV/twenty_boundary.json" 2>&1 | tee "$EV/twenty_boundary.log"; [ "${PIPESTATUS[0]}" = 0 ] || RESULT=1
      runpy "$HERE/real_w1.py" "$EV/w1_real_twenty.json" 2>&1 | tee "$EV/w1_real_twenty.log"; [ "${PIPESTATUS[0]}" = 0 ] || RESULT=1
    fi
  else say "Twenty did not become healthy"; docker logs aosreal-tw-server-1 2>&1 | tail -5; RESULT=1; fi
fi

if [ "$WHAT" = all ] || [ "$WHAT" = chatwoot ]; then
  say "starting Chatwoot (rails, sidekiq, postgres, redis)"
  imgs "$HERE/compose.chatwoot.yml" > "$EV/images_chatwoot.txt"
  UP_CW=1; docker compose -p aosreal --env-file "$SCR/env" -f "$HERE/compose.chatwoot.yml" up -d >"$EV/up_chatwoot.log" 2>&1 || { say "compose up failed"; tail -5 "$EV/up_chatwoot.log"; RESULT=1; }
  if wait_http "http://127.0.0.1:$CWP/api" 420; then
    "$PY" -I "$HERE/chatwoot_setup.py" "$SCR" "$CWP" "$HOOKP" > "$EV/chatwoot_setup.json" || { say "Chatwoot set-up failed"; RESULT=1; }
    if [ -f "$SCR/chatwoot.json" ]; then
      runpy "$HERE/real_chatwoot.py" "$EV/chatwoot_real.json" 2>&1 | tee "$EV/chatwoot_real.log"; [ "${PIPESTATUS[0]}" = 0 ] || RESULT=1
    fi
  else say "Chatwoot did not become healthy"; docker logs aosreal-cw-rails-1 2>&1 | tail -5; RESULT=1; fi
fi

"$PY" -I "$HERE/summarize.py" "$EV" > "$EV/summary.json" 2>"$EV/summarize.err" || RESULT=1
say "summary: $(cat "$EV/summary.json" | head -c 400)"
exit $RESULT
