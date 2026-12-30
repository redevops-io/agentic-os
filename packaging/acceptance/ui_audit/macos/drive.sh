#!/bin/bash
# drive.sh: run the macOS GUI driver (gui.js) in the audited account's GUI session and keep what it shows as evidence.
#
#   drive.sh OUT shot NAME            screenshot -> OUT/shots/NAME.png
#   drive.sh OUT ax NAME [PROCESS]    accessibility tree -> OUT/ax/NAME.json, outline and visible text -> OUT/ax/NAME.txt
#   drive.sh OUT text NAME [PROCESS]  visible text of the front window, fast (gui.js copytext; no positions) -> OUT/ax/NAME.copied.txt
#   drive.sh OUT <gui.js command...>  click, type, key, press, front, windows, ... (see gui.js)
#
# Where it runs: by default here (a Terminal in the audited account). To drive a VM or another machine set UI_AUDIT_REMOTE to the command that
# opens a shell there, e.g. UI_AUDIT_REMOTE="ssh audit-vm"; gui.js is copied to $UI_AUDIT_REMOTE_DIR (default /tmp) first. The command must
# accept the remote command as ONE string, as ssh does; a VM tool's own shell command that quotes its arguments one by one runs the whole string
# as a single word and fails (use ssh with the ssh config the VM tool writes for the instance). Over ssh, macOS privacy protection keeps ~/Desktop, ~/Documents and ~/Downloads from the shell: read a downloaded
# DMG from a Terminal window in the audited session, or copy it out first.
# Screenshots use `screencapture -x` in the session; when that session cannot capture its own screen, set UI_AUDIT_SHOT to a command that
# writes a PNG of the audited display to the path given as its last argument (for a VM: a capture of the VM's own window, never the host screen).
# PROCESS defaults to the launcher, agentic-r0prime; the browser pages of the app are in Safari (PROCESS Safari).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out=${1:?usage: drive.sh OUT COMMAND ...}; shift
cmd=${1:?usage: drive.sh OUT COMMAND ...}
mkdir -p "$out/shots" "$out/ax"
remote_dir=${UI_AUDIT_REMOTE_DIR:-/tmp}

gui() {
  if [ -n "${UI_AUDIT_REMOTE:-}" ]; then
    $UI_AUDIT_REMOTE "cat > '$remote_dir/gui.js'" < "$here/gui.js"
    # shellcheck disable=SC2029
    $UI_AUDIT_REMOTE "osascript -l JavaScript '$remote_dir/gui.js' $(printf "'%s' " "$@")"
  else
    osascript -l JavaScript "$here/gui.js" "$@"
  fi
}

case "$cmd" in
  shot)
    name=${2:?shot NAME}
    if [ -n "${UI_AUDIT_SHOT:-}" ]; then
      $UI_AUDIT_SHOT "$out/shots/$name.png"
    elif [ -n "${UI_AUDIT_REMOTE:-}" ]; then
      $UI_AUDIT_REMOTE "screencapture -x -t png '$remote_dir/ui-audit-shot.png' && cat '$remote_dir/ui-audit-shot.png' && rm -f '$remote_dir/ui-audit-shot.png'" > "$out/shots/$name.png"
    else
      screencapture -x -t png "$out/shots/$name.png"
    fi
    echo "$out/shots/$name.png"
    ;;
  text)
    name=${2:?text NAME [PROCESS]}
    gui copytext "${3:-agentic-r0prime}" > "$out/ax/$name.copied.txt"
    cat "$out/ax/$name.copied.txt"
    ;;
  ax)
    name=${2:?ax NAME [PROCESS]}
    gui ax "${3:-agentic-r0prime}" 60 > "$out/ax/$name.json"
    python3 -I "$here/ax_text.py" "$out/ax/$name.json" | tee "$out/ax/$name.txt"
    ;;
  *)
    gui "$@"
    ;;
esac
