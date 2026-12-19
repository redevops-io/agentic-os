#!/usr/bin/env bash
# The workflow templates (agentic_os/workflows) against REAL Twenty, Chatwoot, ERPNext, Lago and Listmonk, on this machine:
#
#   packaging/acceptance/workflows/run.sh <state dir> [--keep]
#
# 1. writes a fresh environment file in <state dir> (random secrets, free loopback ports, mode 0600);
# 2. starts the cores of compose.yml under a compose project of its own (WF_PROJECT, default wf-templates-<pid>);
# 3. sets each one up through its own API or console (a workspace and API key, an account and inbox, the ERPNext wizard and a key pair,
#    an organization and API key, an API user) and seeds one synthetic business (seed.py);
# 4. runs real_workflows.py through the Projects HTTP routes (the installed app's gate and session for templates 1-3, a hosted app with
#    the operator, admin and tenant approver credentials and AGENTIC_OS_PEOPLE for template 4), then again with every local record
#    deleted (the business keys in the apps still hold; the installation's approval secret is kept in <state dir>);
# 5. removes exactly its own project (`docker compose -p <it> down -v`) unless --keep.
#
# Evidence: <state dir>/evidence.json and <state dir>/evidence-lost.json. Synthetic data only; nothing leaves 127.0.0.1.
# Needs: docker compose, python3, openssl, curl, and an environment where `agentic_os` imports (PYTHON, default .venv/bin/python).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
ST="${1:?usage: run.sh <state dir> [--keep]}"
KEEP="${2:-}"
P="${WF_PROJECT:-wf-templates-$$}"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
mkdir -p "$ST" && chmod 700 "$ST"
ST="$(cd "$ST" && pwd)"
umask 077

rand() { python3 -c 'import secrets,sys; print(secrets.token_hex(int(sys.argv[1])))' "$1"; }
port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'; }

if [ ! -s "$ST/env" ]; then
  {
    echo "WF_PG_PASSWORD=$(rand 16)"; echo "WF_APP_SECRET=$(rand 32)"; echo "WF_CW_SECRET=$(rand 64)"; echo "WF_LAGO_SECRET=$(rand 64)"
    echo "WF_LAGO_RSA=$(openssl genrsa 2048 2>/dev/null | base64 | tr -d '\n')"
    echo "WF_LAGO_K1=$(rand 16)"; echo "WF_LAGO_K2=$(rand 16)"; echo "WF_LAGO_K3=$(rand 16)"
    echo "WF_ERP_DB_ROOT=$(rand 16)"; echo "WF_ERP_ADMIN=$(rand 16)"; echo "WF_LM_ADMIN=$(rand 16)"
    echo "WF_TWENTY_PORT=$(port)"; echo "WF_CHATWOOT_PORT=$(port)"; echo "WF_ERP_PORT=$(port)"; echo "WF_LAGO_PORT=$(port)"; echo "WF_LISTMONK_PORT=$(port)"
  } > "$ST/env"
fi
set -a; . "$ST/env"; set +a
DC=(docker compose -p "$P" --env-file "$ST/env" -f "$HERE/compose.yml")

cleanup() {
  if [ "$KEEP" != "--keep" ]; then "${DC[@]}" down -v --remove-orphans >"$ST/down.log" 2>&1 || true; fi
}
trap cleanup EXIT

wait_http() {   # url, seconds
  local end=$(( $(date +%s) + $2 ))
  until curl -fsS -o /dev/null --max-time 5 "$1"; do
    [ "$(date +%s)" -lt "$end" ] || { echo "timed out waiting for $1" >&2; return 1; }
    sleep 5
  done
}

echo "== starting the cores (project $P)"
"${DC[@]}" up -d >"$ST/up.log" 2>&1
wait_http "http://127.0.0.1:$WF_TWENTY_PORT/healthz" 600
wait_http "http://127.0.0.1:$WF_CHATWOOT_PORT/api" 600
wait_http "http://127.0.0.1:$WF_ERP_PORT/api/method/ping" 1200
wait_http "http://127.0.0.1:$WF_LAGO_PORT/health" 600
wait_http "http://127.0.0.1:$WF_LISTMONK_PORT/" 300

echo "== setting each one up"
TWENTY_BASE="http://127.0.0.1:$WF_TWENTY_PORT" TWENTY_PORT="$WF_TWENTY_PORT" python3 "$HERE/twenty_setup.py" "$ST/twenty.json"
CW_PW="Qa-$(rand 12)!"
CW="$("${DC[@]}" exec -T -e QA_PW="$CW_PW" cw-rails bundle exec rails runner "$(cat "$HERE/chatwoot_seed.rb")" 2>/dev/null | tail -1)"
python3 - "$ST/chatwoot.json" "$WF_CHATWOOT_PORT" "$CW" <<'EOF'
import json, os, sys
d = json.loads(sys.argv[3]); d["base_url"] = f"http://127.0.0.1:{sys.argv[2]}"
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f: json.dump(d, f)
EOF
# the key pair must work before anything is seeded: a worker that started before the site's encryption key was written cannot read it
for try in 1 2 3; do
  WF_ERP_URL="http://127.0.0.1:$WF_ERP_PORT" python3 "$HERE/erpnext_setup.py" "$ST/erpnext.json"
  ERP_AUTH="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("token " + d["api_key"] + ":" + d["api_secret"])' "$ST/erpnext.json")"
  if curl -fsS -o /dev/null -H "Authorization: $ERP_AUTH" "http://127.0.0.1:$WF_ERP_PORT/api/method/frappe.auth.get_logged_user"; then break; fi
  [ "$try" -lt 3 ] || { echo "the ERPNext key pair does not work" >&2; exit 1; }
  "${DC[@]}" restart erp-backend erp-queue >>"$ST/up.log" 2>&1
  wait_http "http://127.0.0.1:$WF_ERP_PORT/api/method/ping" 300
done
unset ERP_AUTH
LAGO_KEY="$(rand 24)"
"${DC[@]}" exec -T -e LAGO_CREATE_ORG=true -e LAGO_ORG_NAME="Workflow Synthetic Co" -e LAGO_ORG_USER_EMAIL="billing.admin@example.invalid" \
  -e LAGO_ORG_USER_PASSWORD="$(rand 16)" -e LAGO_ORG_API_KEY="$LAGO_KEY" lago-api bundle exec rake signup:seed_organization >"$ST/lago_seed.log" 2>&1
python3 - "$ST/lago.json" "$WF_LAGO_PORT" "$LAGO_KEY" <<'EOF'
import json, os, sys
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f: json.dump({"base_url": f"http://127.0.0.1:{sys.argv[2]}", "api_key": sys.argv[3]}, f)
EOF
WF_LM_URL="http://127.0.0.1:$WF_LISTMONK_PORT" python3 "$HERE/listmonk_setup.py" "$ST/listmonk.json"

echo "== seeding one synthetic business"
python3 "$HERE/seed.py" "$ST" acme
LAGO_INVOICE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["lago_invoice"])' "$ST/seeded.json")"
# Lago marks an invoice overdue in a daily job; the seed's invoice is made overdue now (its due date in the past), as that job would
"${DC[@]}" exec -T -e INV="$LAGO_INVOICE" lago-api bundle exec rails runner \
  'i = Invoice.find(ENV.fetch("INV")); i.update!(payment_due_date: Date.new(2026, 11, 15), payment_overdue: true); puts i.payment_overdue' \
  >"$ST/lago_overdue.log" 2>&1
"${DC[@]}" ps --format '{{.Service}} {{.Image}}' >"$ST/images.txt"

# every core still answers (one that stopped since its set-up is a failure of the stack, said so here, not of a template)
wait_http "http://127.0.0.1:$WF_TWENTY_PORT/healthz" 300
wait_http "http://127.0.0.1:$WF_CHATWOOT_PORT/api" 300
wait_http "http://127.0.0.1:$WF_ERP_PORT/api/method/ping" 300
wait_http "http://127.0.0.1:$WF_LAGO_PORT/health" 300

echo "== the four templates"
rm -rf "$ST/run-state"; mkdir -p "$ST/home"
set +e
env -i HOME="$ST/home" PATH=/usr/bin:/bin PYTHONPATH="$ROOT" "$PY" -W ignore "$HERE/real_workflows.py" "$ST" "$ST/evidence.json" t1,t2,t3,t4
A=$?
echo "== again with every local record deleted"
rm -rf "$ST/run-state"; mkdir -p "$ST/home"
env -i HOME="$ST/home" PATH=/usr/bin:/bin PYTHONPATH="$ROOT" "$PY" -W ignore "$HERE/real_workflows.py" "$ST" "$ST/evidence-lost.json" lost
B=$?
set -e
"${DC[@]}" ps -a --format '{{.Service}} {{.State}} {{.Status}}' >"$ST/ps-after.txt" 2>&1 || true
[ "$A" -eq 0 ] && [ "$B" -eq 0 ] && echo "PASS" || { echo "FAIL (templates $A, lost $B)"; exit 1; }
