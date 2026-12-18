#!/usr/bin/env bash
# rAIls community suite: one command to run the public suite on this Docker host.
#
#   ./suite.sh up [PROFILE ...]   generate the secrets (once), start the profiles (default: workflows), wait until every service is
#                                 healthy, create the API keys/accounts the cores need, seed ONE synthetic tenant into every core,
#                                 restart the suites with their keys, check an authenticated read per core, write the manifest
#   ./suite.sh status             what runs, and the health of each service
#   ./suite.sh verify             the authenticated read per core and the tenant read-back again (writes the manifest again)
#   ./suite.sh down               stop and remove the containers; data and keys are kept
#   ./suite.sh reset --yes        remove the containers, their volumes (ALL data of this installation) and the keys file
#
# Options (before the command or after it): --project NAME (compose project, default rails-suite), --build (build the suite images
# from this checkout with Dockerfile.suite instead of pulling them).
#
# Files (directory $SUITE_STATE_DIR, default ./.suite/<project>, mode 0700):
#   keys.env          0600: every setting, generated secret and API key of this installation (the compose --env-file)
#   connections.json  0600: addresses and key REFERENCES (names in keys.env), never a key value; schema in MANIFEST.md
#   model.env         0600, optional: the model the suites call; the desktop app writes it on manifest import (env_dir)
# Nothing secret is printed. Running `up` again is safe: existing secrets, keys and seeded records are kept, never replaced.
# On first `up`, a setting from the environment that names a line of .env.example (TWENTY_PORT=3110 ./suite.sh up) is written to keys.env.
# Needs: Docker with Compose v2.24+, bash, awk, openssl (or /dev/urandom). Python is not needed on the host.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
project="${COMPOSE_PROJECT_NAME:-rails-suite}"
build=0
cmd=""
profiles=()
yes=0
while [ $# -gt 0 ]; do
  case "$1" in
    --project) project="$2"; shift 2;;
    --project=*) project="${1#*=}"; shift;;
    --build) build=1; shift;;
    --yes) yes=1; shift;;
    -h|--help) sed -n '2,22p' "$0"; exit 0;;
    up|down|reset|status|verify) cmd="$1"; shift;;
    -*) echo "unknown option $1" >&2; exit 2;;
    *) [ -n "$cmd" ] || { echo "unknown command $1 (up, status, verify, down, reset)" >&2; exit 2; }; profiles+=("$1"); shift;;
  esac
done
[ -n "$cmd" ] || { sed -n '2,22p' "$0"; exit 2; }
printf '%s' "$project" | grep -Eqx '[a-z0-9][a-z0-9_-]*' || { echo "project name must be lowercase letters, digits, - or _" >&2; exit 2; }

KNOWN_PROFILES="revenue intelligence finance customer-success content security-compliance workflows"
state="${SUITE_STATE_DIR:-$here/.suite/$project}"
keys="$state/keys.env"
umask 077

say() { printf '%s\n' "$*"; }
die() { printf 'suite: %s\n' "$*" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || die "the docker command was not found: install Docker Desktop (Mac/Windows) or Docker Engine (Linux)"
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is needed (docker compose version)"
docker info >/dev/null 2>&1 || die "Docker does not answer: start Docker and run again"

# ---- the keys file -----------------------------------------------------------------------------------------------------
value_of() { # $1=name: the last value in the keys file, or nothing
  [ -f "$keys" ] || return 0
  sed -n "s/^$1=//p" "$keys" | tail -n 1
}
store() { # $1=name $2=value: replace the line, or append. The value travels in the environment, never on a command line.
  local tmp="$keys.tmp.$$"
  NAME="$1" VALUE="$2" awk '
    BEGIN { name = ENVIRON["NAME"]; value = ENVIRON["VALUE"] }
    index($0, name "=") == 1 { if (!done) { print name "=" value; done = 1 }; next }
    { print }
    END { if (!done) print name "=" value }' "$keys" > "$tmp"
  chmod 600 "$tmp"; mv "$tmp" "$keys"
}
init_keys() {
  mkdir -p "$state"; chmod 700 "$state"
  if [ ! -f "$keys" ]; then
    cp "$here/.env.example" "$keys"; chmod 600 "$keys"
    # first run: settings given in the environment (ports, tenant, images) are kept; secrets are never taken from the environment
    local name
    for name in $(sed -n 's/^\([A-Z][A-Z0-9_]*\)=.*/\1/p' "$here/.env.example"); do
      case "$name" in *PASSWORD*|*SECRET*|*_KEY|*_KEY_*|*TOKEN*|*_PASS|OUTREACH_BASIC_AUTH) continue;; esac
      if [ -n "${!name:-}" ]; then store "$name" "${!name}"; fi
    done
    if [ -n "${AOS_BIND_ADDR:-}" ]; then store AOS_BIND_ADDR "$AOS_BIND_ADDR"; fi
    if [ -z "${TWENTY_SERVER_URL:-}" ] && [ -n "${TWENTY_PORT:-}" ]; then store TWENTY_SERVER_URL "http://localhost:$TWENTY_PORT"; fi
    say "settings: $keys (created, mode 0600)"
  fi
  [ -n "$(value_of AGENTIC_OS_PROFILE)" ] || store AGENTIC_OS_PROFILE development
  [ "$(value_of SUITE_ENV_DIR)" = "$state" ] || store SUITE_ENV_DIR "$state"     # compose reads $state/model.env (the chosen model)
  COMPOSE_PROJECT_NAME="$project" REDEVOPS_BUNDLE_ENV="$keys" REDEVOPS_SECRETS_FILE="$state/.no-platform-secrets" \
    sh "$here/bundle-passwords.sh" | sed 's/^/  /'
  if [ "$build" = 1 ] && [ "$(value_of SUITE_REGISTRY)" = "ghcr.io/redevops-io" ]; then
    store SUITE_REGISTRY local; store SUITE_VERSION dev           # a local build never takes the name of a published image
  fi
}

compose() {
  local files=(-f "$here/compose.yml")
  [ "$build" = 1 ] && files+=(-f "$here/compose.build.yml")
  docker compose -p "$project" --env-file "$keys" "${files[@]}" "$@"
}
set_pa() { pa=(); local p; for p in "${profiles[@]}"; do pa+=(--profile "$p"); done; }   # bash 3.2 (macOS) has no mapfile

load_profiles() {
  if [ "${#profiles[@]}" -eq 0 ] && [ -f "$state/profiles" ]; then read -r -a profiles < "$state/profiles"; fi
  if [ "${#profiles[@]}" -eq 0 ]; then profiles=(workflows); fi
  local p
  for p in "${profiles[@]}"; do
    case " $KNOWN_PROFILES " in *" $p "*) ;; *) die "unknown profile $p (one of: $KNOWN_PROFILES)";; esac
  done
}

# ---- waiting -----------------------------------------------------------------------------------------------------------
wait_healthy() { # $1=timeout seconds. Every running service healthy (or running, without a health check); every one-shot exited 0.
  local deadline=$(( $(date +%s) + $1 )) pending svc st health code
  while :; do
    pending=""
    while IFS='|' read -r svc st health code; do
      [ -n "$svc" ] || continue
      case "$st" in
        exited) [ "$code" = 0 ] || die "$svc exited with code $code (docker compose -p $project logs $svc)";;
        running) [ -z "$health" ] || [ "$health" = healthy ] || pending="$pending $svc($health)";;
        *) pending="$pending $svc($st)";;
      esac
    done < <(compose "${pa[@]}" ps -a --format '{{.Service}}|{{.State}}|{{.Health}}|{{.ExitCode}}' 2>/dev/null)
    [ -z "$pending" ] && return 0
    [ "$(date +%s)" -lt "$deadline" ] || die "not healthy within $1 s:$pending"
    sleep 5
  done
}

# grep reads all of it (no -q): with pipefail, a grep that exits early makes compose fail on SIGPIPE and the test false
has_service() { compose "${pa[@]}" config --services 2>/dev/null | grep -x "$1" >/dev/null; }

# ---- keys that only the core itself can make (run inside its container; output captured, never shown) --------------------
provision_chatwoot() {
  has_service chatwoot || return 0
  [ -n "$(value_of CHATWOOT_ADMIN_PASSWORD)" ] || store CHATWOOT_ADMIN_PASSWORD "Aa1!$(openssl rand -hex 12)"
  local out
  out="$(SUITE_TENANT="$(value_of TENANT)" SUITE_EMAIL="suite-admin@example.com" SUITE_PW="$(value_of CHATWOOT_ADMIN_PASSWORD)" \
    compose exec -T -e SUITE_TENANT -e SUITE_EMAIL -e SUITE_PW chatwoot bundle exec rails runner '
      name = ENV.fetch("SUITE_TENANT"); email = ENV.fetch("SUITE_EMAIL")
      a = Account.find_by(name: name) || Account.create!(name: name)
      u = User.find_by(email: email)
      unless u
        u = User.new(name: "Suite Administrator", email: email, password: ENV.fetch("SUITE_PW"), password_confirmation: ENV.fetch("SUITE_PW"))
        u.skip_confirmation!
        u.save!
      end
      AccountUser.find_by(account: a, user: u) || AccountUser.create!(account: a, user: u, role: :administrator)
      inbox = a.inboxes.find_by(name: "Support") || Inbox.create!(account: a, name: "Support", channel: Channel::Api.create!(account: a))
      puts "SUITE_OUT #{a.id} #{inbox.id} #{u.access_token.token}"' 2>/dev/null | grep '^SUITE_OUT ' | tail -n 1)" || true
  [ -n "$out" ] || die "Chatwoot: could not create the account and API token (docker compose -p $project logs chatwoot)"
  set -- $out
  store CHATWOOT_ACCOUNT_ID "$2"; store CHATWOOT_INBOX_ID "$3"; store CHATWOOT_API_TOKEN "$4"
  say "  chatwoot: account, administrator, API inbox and API token ready"
}

provision_lago() {
  has_service lago-api || return 0
  [ -n "$(value_of LAGO_ADMIN_PASSWORD)" ] || store LAGO_ADMIN_PASSWORD "Aa1-$(openssl rand -hex 12)"
  local out
  # Lago's own sign-up service (user, organization, its billing entity, the admin role), run in-process: the HTTP sign-up stays
  # disabled (LAGO_DISABLE_SIGNUP) for everyone else. The API key value is Lago's; it is captured here and only written to the keys file.
  out="$(SUITE_TENANT="$(value_of TENANT)" SUITE_EMAIL="suite-admin@example.com" SUITE_PW="$(value_of LAGO_ADMIN_PASSWORD)" \
    SUITE_CURRENCY="$(value_of SUITE_CURRENCY)" \
    compose exec -T -e SUITE_TENANT -e SUITE_EMAIL -e SUITE_PW -e SUITE_CURRENCY lago-api \
    sh -c 'LAGO_RSA_PRIVATE_KEY="$(cat /keys/rsa.b64)" exec bundle exec rails runner "$0"' '
      name = ENV.fetch("SUITE_TENANT"); email = ENV.fetch("SUITE_EMAIL")
      unless User.exists?(email: email)
        ENV["LAGO_DISABLE_SIGNUP"] = "false"
        r = UsersService.call(:register, email, ENV.fetch("SUITE_PW"), name)
        raise "lago sign-up: #{r.error.class}" unless r.success?
      end
      org = Membership.find_by!(user: User.find_by!(email: email)).organization
      cur = ENV["SUITE_CURRENCY"].presence || "USD"
      be = org.default_billing_entity
      be.update!(default_currency: cur) if be && be.default_currency != cur
      key = org.api_keys.find_by(name: "rails-suite") || org.api_keys.create!(name: "rails-suite")
      puts "SUITE_OUT #{org.id} #{key.value}"' 2>/dev/null | grep '^SUITE_OUT ' | tail -n 1)" || true
  [ -n "$out" ] || die "Lago: could not create the organization and API key (docker compose -p $project logs lago-api)"
  set -- $out
  store LAGO_API_KEY "$3"
  say "  lago: organization, administrator and API key ready"
}

lago_mark_overdue() { # after the seed: the invoices the bootstrap listed (id, issued, due) get those dates; idempotent
  has_service lago-api || return 0
  [ -s "$state/lago_overdue.txt" ] || return 0
  SUITE_OVERDUE="$(cat "$state/lago_overdue.txt")" compose exec -T -e SUITE_OVERDUE lago-api \
    sh -c 'LAGO_RSA_PRIVATE_KEY="$(cat /keys/rsa.b64)" exec bundle exec rails runner "$0"' '
      n = 0
      ENV.fetch("SUITE_OVERDUE").split("\n").each do |line|
        id, issued, due = line.split
        inv = Invoice.find_by(id: id) or next
        next if inv.payment_status.to_s == "succeeded"
        inv.update_columns(issuing_date: Date.parse(issued), payment_due_date: Date.parse(due), payment_overdue: Date.parse(due) < Date.current)
        n += 1
      end
      puts "SUITE_OUT #{n}"' 2>/dev/null | grep '^SUITE_OUT ' >/dev/null || die "Lago: could not set the dates of the overdue invoice"
  say "  lago: overdue invoice dated"
}

provision_changedetection() {
  has_service changedetection || return 0
  local key
  # the datastore file is changedetection.json since 0.50 (url-watches.json before)
  key="$(compose exec -T changedetection python3 -c '
import json, os
f = next(p for p in ("/datastore/changedetection.json", "/datastore/url-watches.json") if os.path.exists(p))
print(json.load(open(f))["settings"]["application"]["api_access_token"])' 2>/dev/null | tail -n 1)" || true
  [ -n "$key" ] || die "changedetection: could not read its API key"
  store CD_API_KEY "$key"
  say "  changedetection: API key read"
}

# the steps that talk HTTP to the cores run in a throwaway container of the Projects image on the suite's network (Python, no host install)
run_bootstrap() { # $1=step
  compose "${pa[@]}" run --rm --no-deps -T --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -e SUITE_PROFILES="${profiles[*]}" -e SUITE_PROJECT="$project" -e SUITE_COMPOSE_FILE="$here/compose.yml" -e SUITE_STATE_HOST="$state" \
    -v "$state:/state" -v "$here/bootstrap:/bootstrap:ro" --entrypoint python projects -I /bootstrap/suite_bootstrap.py "$1"
}

# ---- commands ----------------------------------------------------------------------------------------------------------
case "$cmd" in
  up)
    load_profiles
    t0=$(date +%s)
    say "suite: project $project, profiles: ${profiles[*]}"
    init_keys
    printf '%s\n' "${profiles[*]}" > "$state/profiles"
    set_pa
    if [ "$build" = 1 ]; then compose "${pa[@]}" build; fi       # otherwise `up` pulls each image it does not have yet
    compose "${pa[@]}" up -d --remove-orphans
    say "waiting for the cores (first start takes 5-15 minutes: ERPNext creates its site, Chatwoot and Lago migrate)"
    wait_healthy "${SUITE_WAIT_SECONDS:-1800}"
    t1=$(date +%s); say "healthy after $(( t1 - t0 )) s"
    provision_chatwoot
    provision_lago
    provision_changedetection
    run_bootstrap provision
    compose "${pa[@]}" up -d                       # the suites and Projects pick up the keys (compose recreates only what changed)
    wait_healthy 600
    run_bootstrap seed
    lago_mark_overdue
    run_bootstrap verify
    say "done in $(( $(date +%s) - t0 )) s. Connection manifest: $state/connections.json; keys: $keys (0600)"
    ;;
  status)
    load_profiles; set_pa
    [ -f "$keys" ] || die "no installation $project yet (./suite.sh up)"
    compose "${pa[@]}" ps -a --format 'table {{.Service}}\t{{.State}}\t{{.Health}}\t{{.Ports}}'
    ;;
  verify)
    load_profiles; set_pa
    [ -f "$keys" ] || die "no installation $project yet (./suite.sh up)"
    run_bootstrap verify
    ;;
  down)
    [ -f "$keys" ] || die "no installation $project yet"
    profiles=($KNOWN_PROFILES); set_pa
    compose "${pa[@]}" down --remove-orphans
    ;;
  reset)
    [ "$yes" = 1 ] || die "reset removes every container, volume (all data) and key of installation $project: run ./suite.sh reset --yes"
    if [ -f "$keys" ]; then
      profiles=($KNOWN_PROFILES); set_pa
      compose "${pa[@]}" down --volumes --remove-orphans
    fi
    rm -rf -- "$state"
    say "installation $project removed"
    ;;
esac
