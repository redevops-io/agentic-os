#!/usr/bin/env sh
# This bundle's own passwords and signing keys: every `${NAME:?...}` secret compose.yml refuses to start without (the cores'
# database passwords and app secrets, the suites' control token, the approval secret and the operator sign-in).
# compose.yml has no default for any of them, so every installation gets its own. Run by ./suite.sh and ./bootstrap-secrets.sh.
#
# They are written into this directory's .env (what `docker compose` reads), and ONLY where there is none yet:
# an existing value is never replaced. A database keeps the password its volume was created with, so none is generated
# for a database whose volume already exists, or when Docker cannot be asked. Values are never printed.
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
F="${REDEVOPS_BUNDLE_ENV:-$here/.env}"
SECRETS="${REDEVOPS_SECRETS_FILE:-$HOME/.config/redevops/secrets.env}"

umask 077
if [ ! -f "$F" ]; then
  if [ -f "$here/.env.example" ]; then cp "$here/.env.example" "$F"; else : > "$F"; fi
  echo "  created $F"
fi
chmod 600 "$F"

in_file() { # $1=file $2=name ; the last non-empty value, or nothing
  [ -f "$1" ] || return 0
  sed -n "s/^$2=//p" "$1" | grep -v '^[[:space:]]*$' | tail -n 1 || true
}
current() { # $1=name ; the value compose would use, from the environment, .env or the secrets file
  eval "cur=\${$1:-}"
  [ -n "$cur" ] || cur=$(in_file "$F" "$1")
  [ -n "$cur" ] || cur=$(in_file "$SECRETS" "$1")
  printf '%s' "$cur"
}
hex32() { # 64 hex characters from openssl or /dev/urandom; anything shorter stops the script (never a short or fixed value)
  v=""
  if command -v openssl >/dev/null 2>&1; then v=$(openssl rand -hex 32 2>/dev/null || true); fi
  [ "${#v}" -eq 64 ] || v=$(head -c 32 /dev/urandom 2>/dev/null | od -An -tx1 | tr -d ' \n' || true)
  [ "${#v}" -eq 64 ] || { echo "  could not generate a random value (neither openssl nor /dev/urandom worked)" >&2; exit 1; }
  printf '%s' "$v"
}
store() { # $1=name $2=value ; fills the blank line for the name, or appends. The value goes through the environment, not argv.
  tmp="$F.tmp.$$"
  NAME="$1" VALUE="$2" awk '
    BEGIN { name = ENVIRON["NAME"]; value = ENVIRON["VALUE"] }
    index($0, name "=") == 1 { if (!done) { print name "=" value; done = 1 }; next }
    { print }
    END { if (!done) print name "=" value }' "$F" > "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$F"
}

project="${COMPOSE_PROJECT_NAME:-}"
[ -n "$project" ] || project=$(in_file "$F" COMPOSE_PROJECT_NAME)
[ -n "$project" ] || project=$(basename "$here" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')

# Why Docker could not be asked, said with each password it holds back.
if ! command -v docker >/dev/null 2>&1; then
  docker_ok=0; volumes=""
  docker_why="the docker command was not found on PATH, so nobody could check whether its database volume already exists. Install Docker (or put it on PATH) and run again."
elif volumes=$(docker volume ls --quiet 2>/dev/null); then
  docker_ok=1
else
  docker_ok=0; volumes=""
  docker_why="Docker did not answer 'docker volume ls' (is the Docker engine running?), so nobody could check whether its database volume already exists. Start Docker and run again."
fi

refused=0
password() { # $1=name $2=volume that fixes the password once it exists, or "-"; $3=login for the operator sign-in format
  if [ -n "$(current "$1")" ]; then echo "  $1: already-set"; return 0; fi
  if [ "$2" != "-" ]; then
    if [ "$docker_ok" != 1 ]; then
      echo "  $1: NOT generated - $docker_why" >&2
      refused=1; return 0
    fi
    if printf '%s\n' "$volumes" | grep -qx "${project}_$2"; then
      echo "  $1: NOT generated - the volume ${project}_$2 exists, and its database keeps the password it was created with." >&2
      echo "      Put that password in $F (see 'Upgrading an existing install' in README.md)." >&2
      refused=1; return 0
    fi
  fi
  val=$(hex32) || exit 1
  if [ "${3:-}" = login ]; then store "$1" "operator:$val"; else store "$1" "$val"; fi
  echo "  $1: generated"
}

password POSTIZ_JWT_SECRET -
password TWENTY_DB_PASSWORD twenty_db
password METABASE_DB_PASSWORD metabase_db
password POSTIZ_DB_PASSWORD postiz_db
# the suites and the console
password AGENTIC_OS_APPROVAL_SECRET -
password AGENTIC_OS_CONTROL_TOKEN -
password OUTREACH_BASIC_AUTH - login
# the cores (a key that encrypts data at rest is tied to its database volume like a password)
password TWENTY_APP_SECRET -
password ERPNEXT_DB_ROOT_PASSWORD erpnext_db
password ERPNEXT_ADMIN_PASSWORD erpnext_db
password CHATWOOT_DB_PASSWORD chatwoot_db
password CHATWOOT_SECRET_KEY_BASE chatwoot_db
password LAGO_DB_PASSWORD lago_db
password LAGO_SECRET_KEY_BASE lago_db
password LAGO_ENCRYPTION_PRIMARY_KEY lago_db
password LAGO_ENCRYPTION_DETERMINISTIC_KEY lago_db
password LAGO_ENCRYPTION_KEY_DERIVATION_SALT lago_db
password LISTMONK_DB_PASSWORD listmonk_db
password LISTMONK_ADMIN_PASSWORD listmonk_db
password UMAMI_DB_PASSWORD umami_db
password UMAMI_APP_SECRET -
password METABASE_ADMIN_PASSWORD -

echo "  bundle settings: $F"
if [ "$refused" != 0 ]; then
  echo "  some passwords are still missing; the stack will not start until they are set." >&2
  exit 1
fi
