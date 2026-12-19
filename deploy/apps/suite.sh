#!/usr/bin/env bash
# rAIls community suite: one command to run the public suite on this Docker host.
#
#   ./suite.sh up [PROFILE ...]   generate the secrets (once), start the profiles (default: workflows), wait until every service is
#                                 healthy, create the API keys/accounts the cores need, seed ONE synthetic tenant into every core,
#                                 restart the suites with their keys, check an authenticated read per core, write the manifest
#   ./suite.sh status             what runs, and the health of each service
#   ./suite.sh verify             the authenticated read per core and the tenant read-back again (writes the manifest again)
#   ./suite.sh down               stop and remove the containers; data and keys are kept
#   ./suite.sh reset --yes        remove the containers, their volumes (ALL data of this installation) and its state folder
#
# Options (before the command or after it): --project NAME (compose project, default rails-suite), --build (build the suite images
# from this checkout with Dockerfile.suite instead of pulling them). Without --build, `up` pulls the published images, and builds
# them from this checkout when one cannot be pulled (not published yet, or not public), saying so.
#
# Files (directory $SUITE_STATE_DIR, default ./.suite/<project>, mode 0700; suite.sh marks it with .rails-suite-state, and
# `reset` deletes only a folder with that mark that holds only the files below):
#   keys.env          0600: every setting, generated secret and API key of this installation (the compose --env-file)
#   connection-manifest.json  0600: addresses and key REFERENCES (names in keys.env), never a key value; schema in MANIFEST.md;
#                     the desktop app imports it (Apps > Import suite connections: choose it and keys.env)
#   model.env         0600, optional: the model the suites call; the full desktop app writes it into the manifest's env_dir
#                     (this folder, only while it passes the checks in MANIFEST.md), or you write it
# Nothing secret is printed. Running `up` again is safe: existing secrets, keys and seeded records are kept, never replaced.
# keys.env is the ONLY source of this installation's settings and secrets: every name it holds (and every variable the compose
# files read) is removed from this script's environment before Docker sees it, so an exported AGENTIC_OS_CONTROL_TOKEN or LAGO_API_KEY
# never replaces the installation's own. On the first `up` only, a non-secret setting from the environment (TWENTY_PORT=3110
# ./suite.sh up) is copied into keys.env; secrets are never taken from the environment, and later values from it are ignored (named).
# Needs: Docker with Compose v2.24+, bash, awk, and openssl or /dev/urandom. Python is not needed on the host.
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
MARKER=".rails-suite-state"
umask 077

say() { printf '%s\n' "$*"; }
die() { printf 'suite: %s\n' "$*" >&2; exit 1; }

check_private_file() { # the importer reads keys.env only as a regular 0600 file of this user, not a link; so is the manifest
  [ -f "$1" ] && [ ! -L "$1" ] && [ -O "$1" ] || die "$1 is not a regular file owned by you"
  case "$(ls -ln "$1" | cut -c1-10)" in -rw-------) ;; *) chmod 600 "$1"; case "$(ls -ln "$1" | cut -c1-10)" in -rw-------) ;; *) die "$1 is not mode 0600";; esac;; esac
}

# ---- keys.env is the only source ---------------------------------------------------------------------------------------
# Compose takes a variable from the shell before the --env-file, so an exported name would silently replace the installation's
# value (and keys.env would stay empty for it). Every name of .env.example and every ${NAME} of the compose files is taken out of
# this process's environment here, before anything runs; non-secret ones are remembered for a first run.
is_secret_name() { case "$1" in *PASSWORD*|*SECRET*|*_KEY|*_KEY_*|*TOKEN*|*_PASS|*_PASS_*|*API_USER*|OUTREACH_BASIC_AUTH) return 0;; esac; return 1; }
first_run=()      # NAME=value: non-secret settings from the shell, written to keys.env on the first `up` only
from_shell=()     # names that were set in the shell (reported, never their values)
for _name in $({ sed -n 's/^#* *\([A-Z][A-Z0-9_]*\)=.*/\1/p' "$here/.env.example"
                 cat "$here"/compose*.yml | grep -o '\${[A-Z][A-Z0-9_]*' | tr -d '${' || true; } | sort -u); do
  if [ -n "${!_name:-}" ]; then
    from_shell+=("$_name")
    is_secret_name "$_name" || first_run+=("$_name=${!_name}")
  fi
  unset "$_name"
done
unset _name
first_run_value() { local kv; for kv in ${first_run[@]+"${first_run[@]}"}; do [ "${kv%%=*}" = "$1" ] && { printf '%s' "${kv#*=}"; return 0; }; done; return 0; }

rand_hex() { # $1=bytes: a random hex string, from openssl or /dev/urandom; never a short or fixed value
  local v=""
  if command -v openssl >/dev/null 2>&1; then v="$(openssl rand -hex "$1" 2>/dev/null || true)"; fi
  [ "${#v}" -eq $(( $1 * 2 )) ] || v="$(head -c "$1" /dev/urandom 2>/dev/null | od -An -tx1 | tr -d ' \n' || true)"
  [ "${#v}" -eq $(( $1 * 2 )) ] || die "could not generate a random value (neither openssl nor /dev/urandom worked)"
  printf '%s' "$v"
}

# ---- the state folder: suite.sh deletes only a folder it made -----------------------------------------------------------
only_state_files() { # every entry of $state is a regular file that suite.sh or the bootstrap writes
  local f
  for f in "$state"/* "$state"/.[!.]* "$state"/..?*; do
    [ -e "$f" ] || [ -L "$f" ] || continue
    [ -f "$f" ] && [ ! -L "$f" ] || return 1
    # dot names: the marker, and the desktop app's model.env temp file (old name .model.env.<x>.tmp; now model.env.<hex>.tmp).
    # Every other dot name is foreign, so that reset (which removes these by name) never leaves the folder non-empty.
    case "${f##*/}" in
      "$MARKER"|.model.env.*.tmp) ;;
      .*) return 1;;
      keys.env|connection-manifest.json|connections.json|seed.json|model.env|profiles|lago_overdue.txt|model.env.*.tmp|*.tmp|*.tmp.*) ;;
      *) return 1;;
    esac
  done
  return 0
}
claim_state() { # create the folder and mark it, or accept an existing one only if suite.sh made it
  [ -n "$state" ] || die "SUITE_STATE_DIR is empty"
  [ ! -L "$state" ] || die "$state is a symbolic link; point SUITE_STATE_DIR at a real folder"
  if [ -e "$state" ]; then
    [ -d "$state" ] || die "$state exists and is not a folder"
    if [ ! -f "$state/$MARKER" ] && ! only_state_files; then
      die "$state already holds files that suite.sh did not write; choose an empty or new folder for SUITE_STATE_DIR"
    fi
  fi
  mkdir -p "$state"; chmod 700 "$state"
  [ -f "$state/$MARKER" ] || printf 'state folder of the rails community suite, compose project %s (./suite.sh reset deletes it)\n' "$project" > "$state/$MARKER"
}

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
  claim_state
  local kv ignored=""
  if [ ! -f "$keys" ]; then
    cp "$here/.env.example" "$keys"; chmod 600 "$keys"
    # first run: settings given in the environment (ports, tenant, images) are kept; secrets are never taken from the environment
    for kv in ${first_run[@]+"${first_run[@]}"}; do store "${kv%%=*}" "${kv#*=}"; done
    if [ -z "$(first_run_value TWENTY_SERVER_URL)" ] && [ -n "$(first_run_value TWENTY_PORT)" ]; then
      store TWENTY_SERVER_URL "http://localhost:$(first_run_value TWENTY_PORT)"
    fi
    say "settings: $keys (created, mode 0600)"
    for kv in ${from_shell[@]+"${from_shell[@]}"}; do if is_secret_name "$kv"; then ignored="$ignored $kv"; fi; done
  else
    for kv in ${from_shell[@]+"${from_shell[@]}"}; do ignored="$ignored $kv"; done
  fi
  [ -z "$ignored" ] || say "ignored from your shell:$ignored (this installation uses its own values in $keys; edit that file to change one)"
  [ -n "$(value_of AGENTIC_OS_PROFILE)" ] || store AGENTIC_OS_PROFILE development
  [ "$(value_of SUITE_ENV_DIR)" = "$state" ] || store SUITE_ENV_DIR "$state"     # compose reads $state/model.env (the chosen model)
  COMPOSE_PROJECT_NAME="$project" REDEVOPS_BUNDLE_ENV="$keys" REDEVOPS_SECRETS_FILE="$state/.no-platform-secrets" \
    sh "$here/bundle-passwords.sh" | sed 's/^/  /'
  if [ "$build" = 1 ] && [ "$(value_of SUITE_REGISTRY)" = "ghcr.io/redevops-io" ]; then use_local_images; fi
}
use_local_images() { # a local build never takes the name of a published image, nor another installation's local name
  store SUITE_REGISTRY "local/$project"; store SUITE_VERSION dev
}

ensure_suite_images() { # without --build: pull each suite image not present; if one cannot be pulled, build them all from this checkout
  [ "$build" = 1 ] && return 0
  local img err missing=""
  for img in $(compose "${pa[@]}" config --images 2>/dev/null | grep '/rails-suite-' || true); do
    docker image inspect "$img" >/dev/null 2>&1 && continue
    case "$img" in local/*) missing="$img: a local build that is no longer on this machine"; break;; esac
    say "pulling $img"
    if ! err="$(docker pull -q "$img" 2>&1 >/dev/null)"; then
      missing="$img: $(printf '%s' "$err" | tail -n 1 | cut -c1-200)"; break
    fi
  done
  [ -n "$missing" ] || return 0
  say "the suite image could not be pulled ($missing)."
  say "It is not published yet, or not public. Building the suite images from this checkout instead (Dockerfile.suite, public"
  say "sources only; a few minutes, once). To use published images later, set SUITE_REGISTRY=ghcr.io/redevops-io and SUITE_VERSION in"
  say "$keys and run ./suite.sh up again."
  build=1
  use_local_images
}

warn_loopback_model() { # a model address of 127.0.0.1/localhost in model.env is the container itself, not this computer
  local url
  url="$(sed -n 's/^REDEVOPS_LLM_BASE_URL=//p' "$state/model.env" 2>/dev/null | tail -n 1 || true)"
  case "$url" in
    *://127.*|*://localhost*|*://\[::1\]*|*://0.0.0.0*|*@127.*|*@localhost*)
      say "note: model.env points the suites at a loopback address, which inside a container is the container itself."
      say "      Use host.docker.internal instead of 127.0.0.1/localhost (README, \"Model endpoint\")";;
  esac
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
  local out pw
  if [ -z "$(value_of CHATWOOT_ADMIN_PASSWORD)" ]; then pw="$(rand_hex 16)"; store CHATWOOT_ADMIN_PASSWORD "Aa1!$pw"; fi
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
  local out pw
  if [ -z "$(value_of LAGO_ADMIN_PASSWORD)" ]; then pw="$(rand_hex 16)"; store LAGO_ADMIN_PASSWORD "Aa1-$pw"; fi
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
    warn_loopback_model
    ensure_suite_images
    if [ "$build" = 1 ]; then compose "${pa[@]}" build; fi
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
    vrc=0; run_bootstrap verify || vrc=$?        # the manifest is written either way; its path is printed before the exit code
    check_private_file "$keys"; check_private_file "$state/connection-manifest.json"
    say "done in $(( $(date +%s) - t0 )) s. Keys: $keys (0600)"
    say "Connection manifest: $(cd "$state" && pwd -P)/connection-manifest.json"
    say "Next: import it in the desktop: Apps › Import suite connections, and choose that file and keys.env next to it"
    [ "$vrc" = 0 ] || die "not every service is ready (see the lines above; Postiz needs its API key by hand, README \"Not included\")"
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
    # The state folder is checked BEFORE anything is removed: only a folder suite.sh marked, holding only the files it writes,
    # and never /, the home folder or this directory. Its files are then removed by name and the folder with rmdir (no recursion).
    real=""
    if [ -e "$state" ] || [ -L "$state" ]; then
      { [ ! -L "$state" ] && [ -d "$state" ]; } || die "$state is not a folder suite.sh made: nothing removed"
      real="$(cd "$state" && pwd -P)"
      case "$real" in
        ""|/|"$(cd "${HOME:-/}" 2>/dev/null && pwd -P)"|"$(cd "$here" && pwd -P)"|"$(cd "$here/.suite" 2>/dev/null && pwd -P)")
          die "refusing to delete $state: nothing removed";;
      esac
      [ -f "$real/$MARKER" ] || die "$state has no $MARKER, so suite.sh did not make it: nothing removed (delete it yourself if it is yours)"
      only_state_files || die "$state holds files suite.sh did not write: nothing removed. Move them out and run reset again"
    fi
    if [ -f "$keys" ]; then
      profiles=($KNOWN_PROFILES); set_pa
      # an incomplete keys.env (an interrupted first up) makes compose refuse to read the file: the label cleanup below still runs
      compose "${pa[@]}" down --volumes --remove-orphans || say "compose could not read $keys; removing this project's resources by label"
    fi
    # whatever is left of this compose project (also when keys.env is gone): containers, volumes, networks with its label only
    ids="$(docker ps -aq --filter "label=com.docker.compose.project=$project" 2>/dev/null || true)"
    [ -z "$ids" ] || docker rm -f $ids >/dev/null || true
    ids="$(docker volume ls -q --filter "label=com.docker.compose.project=$project" 2>/dev/null || true)"
    [ -z "$ids" ] || docker volume rm $ids >/dev/null || true
    ids="$(docker network ls -q --filter "label=com.docker.compose.project=$project" 2>/dev/null || true)"
    [ -z "$ids" ] || docker network rm $ids >/dev/null || true
    left="$(docker volume ls -q --filter "label=com.docker.compose.project=$project" 2>/dev/null || true)"
    [ -z "$left" ] || die "these volumes of $project are still there (in use?): $(echo $left)"
    if [ -n "$real" ]; then
      ( cd "$real" && rm -f -- keys.env connection-manifest.json connections.json seed.json model.env profiles lago_overdue.txt ./*.tmp ./*.tmp.* ./.model.env.*.tmp "$MARKER" )
      rmdir -- "$real"
    fi
    say "installation $project removed (containers, volumes, networks and its state folder)"
    ;;
esac
