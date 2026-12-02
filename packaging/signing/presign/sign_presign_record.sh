#!/bin/bash
# Owner step: sign the pre-sign qualification record with the release key (namespace redevops-presign@v1).
#
#   packaging/signing/presign/sign_presign_record.sh --record presign-record.json [--confirm-sha256 HEX]
#       the release key must be in YOUR ssh-agent first:  ssh-add <your release private key>   (that is where its passphrase is asked)
#   packaging/signing/presign/sign_presign_record.sh --record R --private-key THROWAWAY_KEY --pubkey THROWAWAY_KEY.pub --fingerprint SHA256:... --confirm-sha256 HEX [--repo CHECKOUT]
#       a DRY RUN with a throwaway key (no agent, no release key): the same checks, the same signature format, the record it signs is a test record.
#
# What it does, in order: shows what the record says (commit, tree, verdict, installer hashes, the gates and classes it holds); asks you to TYPE its sha256 (or takes
# --confirm-sha256); checks that the key in the agent is the release key; signs the record once; verifies the new signature with presign_record.py exactly as a signing
# step will; prints the files to commit. It signs nothing else, uploads nothing, and does not commit. Never put a key or passphrase in an argument, a file of the repository, or a chat.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"; ROOT="$(cd "$HERE/../../.." && pwd -P)"
REC="" CONFIRM="" PRIV="" PUB="$HERE/../release-signing-key.pub" FPR="" NS="redevops-presign@v1"
while [ $# -gt 0 ]; do
  case "$1" in
    --record) REC="${2:?}"; shift 2 ;;
    --confirm-sha256) CONFIRM="${2:?}"; shift 2 ;;
    --private-key) PRIV="${2:?}"; shift 2 ;;
    --pubkey) PUB="${2:?}"; shift 2 ;;
    --fingerprint) FPR="${2:?}"; shift 2 ;;
    --repo) ROOT="${2:?}"; shift 2 ;;
    -h|--help) sed -n '2,14p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
fail() { echo "STOP: $*" >&2; exit 1; }
[ -n "$REC" ] && [ -f "$REC" ] || fail "--record FILE (the record made by gate_retention.py --scope presign --record-out)"
[ -f "$PUB" ] || fail "public key not found: $PUB"
TEST_KEY=0; [ -z "$PRIV" ] || TEST_KEY=1
if [ "$TEST_KEY" = 0 ]; then
  FPR="$(python3 -I -c 'import re,sys; sys.path.insert(0, sys.argv[1]); import presign_record as p; print(p.RELEASE_KEY_FINGERPRINT)' "$HERE/..")"
else
  [ -n "$FPR" ] || fail "a throwaway key needs --fingerprint"
  echo "*** DRY RUN WITH A THROWAWAY KEY: the signature made here is a test and would be refused by the real verifier ***"
fi
echo "1/5 what the record says"
python3 -I - "$REC" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
print("  schema        ", r.get("schema"), "stage", r.get("stage"))
print("  produced by   ", r.get("produced_by", {}).get("tool"), "at scope", r.get("produced_by", {}).get("scope"), "on", r.get("produced_by", {}).get("created"))
print("  commit / tree ", r.get("candidate", {}).get("commit"), r.get("candidate", {}).get("tree"))
print("  verdict       ", r.get("verdict"), "| blocking", len(r.get("blocking", [])), "| excepted", len(r.get("excepted", [])))
print("  gates         ", len(r.get("satisfied_gates", [])), "satisfied; classes", {k: v.get("satisfied") for k, v in r.get("by_class", {}).items()})
print("  installers    ")
for v, h in sorted(r.get("artifacts", {}).items()):
    print("     ", f"{v:28}", h)
print("  black-box     ", "package", r.get("blackbox", {}).get("package_sha256"), "result", r.get("blackbox", {}).get("result_sha256"))
print("  ui override   ", sorted({str(u.get("override")) for u in r.get("ui", [])}), "| ui asset", r.get("candidate", {}).get("ui_asset_sha256"))
PY
GOT="$(shasum -a 256 "$REC" | awk '{print $1}')"
echo "2/5 the record's sha256 is $GOT"
if [ -z "$CONFIRM" ]; then printf "  type that sha256 to sign exactly this record: "; read -r CONFIRM </dev/tty; fi
[ "$CONFIRM" = "$GOT" ] || fail "the typed sha256 is not the record's: nothing was signed"
echo "3/5 the key"
if [ "$TEST_KEY" = 0 ]; then
  /usr/bin/ssh-add -l | grep -qF "${FPR#SHA256:}" || fail "the release key ($FPR) is not in your ssh-agent: ssh-add it first"
  [ "$(ssh-keygen -lf "$PUB" | awk '{print $2}')" = "$FPR" ] || fail "$PUB is not the release public key"
  KEYARG=("$PUB")
else
  KEYARG=("$PRIV")
fi
rm -f "$REC.sig"
echo "4/5 sign (namespace $NS)"
ssh-keygen -q -Y sign -f "${KEYARG[0]}" -n "$NS" "$REC"
[ -f "$REC.sig" ] || fail "no signature was written"
echo "5/5 verify it the way a signing step will"
COMMIT="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["candidate"]["commit"])' "$REC")"
TREE="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["candidate"]["tree"])' "$REC")"
python3 -I "$HERE/../presign_record.py" verify --record "$REC" --sig "$REC.sig" --pubkey "$PUB" --fingerprint "$FPR" --repo "$ROOT" --commit "$COMMIT" --tree "$TREE" --stage presign --record-only
echo
echo "SIGNED OK: $REC.sig (sha256 $(shasum -a 256 "$REC.sig" | awk '{print $1}'))"
[ "$TEST_KEY" = 0 ] && echo "Commit with the re-pin change:  cp $REC packaging/signing/presign/presign-record.json; cp $REC.sig packaging/signing/presign/presign-record.json.sig" || echo "(test key: do not commit these files)"
