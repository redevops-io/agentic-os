#!/usr/bin/env bash
# gh release download, retried only when GitHub itself answers with a server error (HTTP 5xx). Arguments are those of `gh release download`.
#
# Why: published-artifacts acceptance run 46734990422 (job windows-x64 nsis exe) stopped at "HTTP 500 (https://api.github.com/repos/.../releases/assets/<id>)"
# on an asset that exists (state uploaded, size 534) and downloaded again within the hour. A rate limit (403/429), a refused token (401),
# a missing asset (404) and a wrong name are NOT retried: they are answers about the release, and they fail at once.
# Exit status: 0 downloaded; 75 still a server error after the last try (the acceptance must not read that as "no matching asset"); anything else is gh's own status.
# GH_DOWNLOAD_TRIES (default 4) and GH_DOWNLOAD_PAUSE (seconds, default 15, multiplied by the try number) are for tests and for slow days.
tries="${GH_DOWNLOAD_TRIES:-4}"
pause="${GH_DOWNLOAD_PAUSE:-15}"
n=1
while :; do
  # A try that failed part-way leaves files behind, and gh refuses to overwrite them ("already exists"), which would turn a retry into a second failure (seen in the
  # privacy job of #984: the first try got one asset, then HTTP 500 on the next; the second try died on the first asset). From the second try on, --clobber.
  if [ "$n" -gt 1 ]; then out="$(gh release download "$@" --clobber 2>&1)"; else out="$(gh release download "$@" 2>&1)"; fi
  rc=$?
  [ -n "$out" ] && printf '%s\n' "$out" >&2
  [ "$rc" -eq 0 ] && exit 0
  if ! printf '%s' "$out" | grep -Eq 'HTTP 5[0-9][0-9]'; then
    exit "$rc"
  fi
  if [ "$n" -ge "$tries" ]; then
    echo "gh_release_download: GitHub answered with a server error on every one of $tries tries" >&2
    exit 75
  fi
  echo "gh_release_download: server error, try $n of $tries; waiting $((pause * n)) s" >&2
  sleep $((pause * n))
  n=$((n + 1))
done
