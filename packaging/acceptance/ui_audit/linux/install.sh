#!/bin/bash
# install.sh INSTALLER SHA256 OUT: check the installer is the audited bytes and install it as a Linux desktop user does.
#   .deb       sudo apt install ./FILE (apt resolves its dependencies, as Software/apt does for a user); the package, its files and desktop entry are recorded
#   .AppImage  copied to ~/Applications (or $APPIMAGE_DIR) and made executable; it is run with ITS OWN runtime later (never extracted: an extracted
#              payload is not what a user runs). Whether libfuse2 is present is recorded: stock Ubuntu 24.04 has fuse3 only.
# Writes OUT/install.txt. Refused when the sha256 differs.
set -euo pipefail
file=${1:?usage: install.sh INSTALLER SHA256 OUT}; want=${2:?SHA256}; out=${3:?OUT}
mkdir -p "$out"
log="$out/install.txt"
got=$(sha256sum "$file" | awk '{print $1}')
echo "installer: $(basename "$file")  sha256 $got" | tee "$log"
[ "$got" = "$want" ] || { echo "REFUSED: sha256 $got is not the audited $want" | tee -a "$log"; exit 1; }
{ echo "--- os"; cat /etc/os-release; uname -srm; echo "session: ${XDG_SESSION_TYPE:-?} ${XDG_CURRENT_DESKTOP:-?}"; } >> "$log"
case "$file" in
  *.deb)
    pkg=$(dpkg-deb -f "$file" Package)
    if dpkg -s "$pkg" >/dev/null 2>&1; then echo "note: $pkg $(dpkg-query -W -f='${Version}' "$pkg") is installed: this is an upgrade" | tee -a "$log"; fi
    sudo apt-get install -y "$(readlink -f "$file")" 2>&1 | tee -a "$log"
    { echo "--- package"; dpkg -s "$pkg" | grep -E '^(Package|Version|Architecture|Depends):'
      echo "--- files"; dpkg -L "$pkg"
      echo "--- desktop entries"   # one path per line: the deb's entry has spaces in its name ("Agentic Apps R0-prime.desktop")
      dpkg -L "$pkg" | grep '\.desktop$' | while IFS= read -r d; do
        echo "$d"; if desktop-file-validate "$d" 2>&1; then echo "desktop-file-validate: ok"; else echo "desktop-file-validate: FAILED"; fi
      done; } >> "$log"
    ;;
  *.AppImage)
    dir=${APPIMAGE_DIR:-$HOME/Applications}
    mkdir -p "$dir"
    cp "$file" "$dir/"
    chmod +x "$dir/$(basename "$file")"
    { echo "installed: $dir/$(basename "$file")"
      echo "--- fuse"; (ldconfig -p | grep -E 'libfuse(3)?\.so' || echo "no libfuse in the linker cache"); ls -l /dev/fuse 2>&1 || true
      echo "--- runtime"; file "$dir/$(basename "$file")"; } >> "$log"
    ;;
  *) echo "REFUSED: not a .deb or an .AppImage" | tee -a "$log"; exit 1 ;;
esac
echo "installed (first start: by the auditor, from the menu or the file manager)" | tee -a "$log"
