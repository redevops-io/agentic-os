#!/usr/bin/env bash
# gh release download, retried only when GitHub answers with a server error (HTTP 5xx), and NEVER accepted until every file it wrote is complete and verified.
# Arguments are those of `gh release download` (the tag first; -R, -D and -p as usual).
#
# After each try the files are checked against the release API's own record of each asset (gh_release_verify.py): the size and the sha256 digest. A partial file, a file
# of the wrong size and a file with the right size and other bytes are deleted before anything else happens, and the download is tried again. A release asset that has no
# digest in the API fails, unless the call site names, in GH_DOWNLOAD_DIGEST_UNAVAILABLE_OK, what verifies it instead (no call site in this repository does).
#
# Why: published-artifacts acceptance run 46734990422 stopped at "HTTP 500 (https://api.github.com/repos/.../releases/assets/<id>)" on an asset that exists; the privacy job of #984
# then showed that a retry after a part-way failure died on 'already exists'. A rate limit (403/429), a refused token (401), a missing asset (404) and a wrong name are not
# retried: they are answers about the release, and they fail at once.
# Exit status: 0 downloaded and verified; 75 still a server error after the last try; 76 a size or digest mismatch after the last try (the files are deleted); 77 an asset with no
# digest and no declared other means; 78 the check itself could not be made; anything else is gh's own status.
# GH_DOWNLOAD_TRIES (default 4) and GH_DOWNLOAD_PAUSE (seconds, default 15, times the try number) are for tests and for slow days.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
tries="${GH_DOWNLOAD_TRIES:-4}"
pause="${GH_DOWNLOAD_PAUSE:-15}"
tag="" repo="${GITHUB_REPOSITORY:-}" dir="."
args=("$@")
i=0
while [ "$i" -lt "${#args[@]}" ]; do
  a="${args[$i]}"
  case "$a" in
    -R|--repo) repo="${args[$((i+1))]}"; i=$((i+1)) ;;
    -D|--dir) dir="${args[$((i+1))]}"; i=$((i+1)) ;;
    -p|--pattern|-A|--archive) i=$((i+1)) ;;
    -*) ;;
    *) [ -n "$tag" ] || tag="$a" ;;
  esac
  i=$((i+1))
done
[ -n "$tag" ] && [ -n "$repo" ] || { echo "gh_release_download: a tag and a repository (-R or GITHUB_REPOSITORY) are needed to verify the download" >&2; exit 78; }
verify() {
  python3 -I "$HERE/gh_release_verify.py" --repo "$repo" --tag "$tag" --dir "$dir" ${GH_DOWNLOAD_DIGEST_UNAVAILABLE_OK:+--digest-unavailable-ok "$GH_DOWNLOAD_DIGEST_UNAVAILABLE_OK"}
}
n=1
while :; do
  # a try that failed part-way leaves files behind, and gh refuses to overwrite them: from the second try on, --clobber (the leftovers were already deleted if they did not verify)
  if [ "$n" -gt 1 ]; then out="$(gh release download "$@" --clobber 2>&1)"; else out="$(gh release download "$@" 2>&1)"; fi
  rc=$?
  [ -n "$out" ] && printf '%s\n' "$out" >&2
  if [ "$rc" -eq 0 ]; then
    verify; vrc=$?
    [ "$vrc" -eq 0 ] && exit 0
    [ "$vrc" -eq 77 ] || [ "$vrc" -eq 78 ] && exit "$vrc"                  # no digest to check against, or the check could not be made: retrying changes neither
    rc=$vrc                                                                  # 75 (the API) and 76 (a wrong file, already deleted) are retried
  else
    verify >/dev/null 2>&1 || true                                          # a failed try's leftovers that do not verify are deleted before the next try
    printf '%s' "$out" | grep -Eq 'HTTP 5[0-9][0-9]' || exit "$rc"
    rc=75
  fi
  if [ "$n" -ge "$tries" ]; then
    echo "gh_release_download: $([ "$rc" -eq 76 ] && echo "the download was incomplete or wrong on every one of $tries tries" || echo "GitHub answered with a server error on every one of $tries tries")" >&2
    exit "$rc"
  fi
  echo "gh_release_download: try $n of $tries failed ($([ "$rc" -eq 76 ] && echo "files incomplete or wrong, deleted" || echo "server error")); waiting $((pause * n)) s" >&2
  sleep $((pause * n))
  n=$((n + 1))
done
