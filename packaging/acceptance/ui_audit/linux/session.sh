#!/bin/bash
# session.sh OUT: a desktop session for a Linux VM that has no display of its own (for example a cloud or local VM reached over ssh).
# Prefer a real graphical login (GNOME on Ubuntu desktop): use this only where there is none. It starts, as the audited user:
#   Xvfb on :1, the systemd user bus (as a real login has; a private dbus-run-session breaks snap Firefox), the REAL gnome-keyring Secret Service
#   with the login collection unlocked the way pam_gnome_keyring does at login, and XFCE with Firefox as the default browser.
# The keyring password is random, lives only in $XDG_RUNTIME_DIR (tmpfs, mode 0600) and is never printed. The session's environment is written to
# OUT/session.env (names and values of DISPLAY, DBUS_SESSION_BUS_ADDRESS, XDG_*, GNOME_KEYRING_*, MOZ_MARIONETTE): source it before the other scripts.
# Size: UI_AUDIT_W x UI_AUDIT_H (1920x1080). Browser: UI_AUDIT_BROWSER_DESKTOP (firefox_firefox.desktop, the snap Firefox Ubuntu ships).
set -u
out=${1:?usage: session.sh OUT}
mkdir -p "$out"
W=${UI_AUDIT_W:-1920}; H=${UI_AUDIT_H:-1080}
export DISPLAY=:1
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export XDG_CURRENT_DESKTOP=XFCE XDG_SESSION_DESKTOP=xfce XDG_SESSION_TYPE=x11 DESKTOP_SESSION=xfce
export MOZ_MARIONETTE=1          # lets browser.py attach to the Firefox the app opens (geckodriver --connect-existing)
export UI_AUDIT_ENV="$out/session.env" UI_AUDIT_BROWSER_DESKTOP=${UI_AUDIT_BROWSER_DESKTOP:-firefox_firefox.desktop}
pkill -u "$(id -u)" -x Xvfb 2>/dev/null; sleep 0.5
Xvfb :1 -screen 0 "${W}x${H}x24" -dpi 96 -nolisten tcp > "$out/xvfb.log" 2>&1 &
sleep 1.5
inner() {
  pw="$XDG_RUNTIME_DIR/ui-audit-keyring-pw"
  if [ ! -s "$pw" ]; then (umask 077; head -c 18 /dev/urandom | base64 | tr -d '\n' > "$pw"); fi
  eval "$(gnome-keyring-daemon --daemonize --login < "$pw")"
  eval "$(gnome-keyring-daemon --start --components=secrets,pkcs11)"
  export GNOME_KEYRING_CONTROL SSH_AUTH_SOCK
  env | grep -E '^(DISPLAY|DBUS_SESSION_BUS_ADDRESS|XDG_[A-Z_]*|GNOME_KEYRING[A-Z_]*|MOZ_MARIONETTE|DESKTOP_SESSION)=' | sed 's/^/export /' > "$UI_AUDIT_ENV"
  xdg-settings set default-web-browser "$UI_AUDIT_BROWSER_DESKTOP" 2>/dev/null
  xdg-mime default "$UI_AUDIT_BROWSER_DESKTOP" x-scheme-handler/http x-scheme-handler/https text/html 2>/dev/null
  exec xfce4-session
}
export -f inner
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
nohup setsid bash -c inner > "$out/session.log" 2>&1 < /dev/null &
sleep 6
cut -d= -f1 "$out/session.env"
