#!/bin/bash
# keychain_check.sh SERVICE [OUT_FILE]: is the app's credential-store item in the audited user's login keychain, and what are its attributes?
# Prints the item's attributes (service, account, label, creation and modification dates, access group if any) and never its secret: no -w, no -g.
# The launcher's item: service io.redevops.agentic-apps.r0prime.credentials (DMG), io.redevops.agentic-apps.credentials (Store build),
# account credential-store-master-key-v1. Run it in the audited account (it reads that user's keychains). Exit 0 present, 1 absent.
set -uo pipefail
service=${1:?usage: keychain_check.sh SERVICE [OUT_FILE]}
out=${2:-/dev/stdout}
{
  echo "# keychain item for service $service, $(date -u +%Y-%m-%dT%H:%M:%SZ), user uid $(id -u)"
  echo "# keychains searched:"; security list-keychains -d user
  if security find-generic-password -s "$service" >/tmp/ui-audit-kc.$$ 2>&1; then
    grep -E '^(keychain|class):|"(svce|acct|labl|cdat|mdat|agrp|desc)"' /tmp/ui-audit-kc.$$
    echo "present: yes"
    rc=0
  else
    echo "present: no ($(tail -1 /tmp/ui-audit-kc.$$))"
    rc=1
  fi
  rm -f /tmp/ui-audit-kc.$$
} > "$out"
[ "$out" = /dev/stdout ] || cat "$out"
exit ${rc:-1}
