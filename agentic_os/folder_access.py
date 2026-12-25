"""Can THIS process read a folder, and if not, what the person can do about it. Shared by every build (deb, AppImage, DMG, Windows,
the Mac App Store and the snap); docs/DESKTOP_SOURCE_REGISTRATION.md section "Verifying access".

Principle: detect the capability, verify the permission, offer the remedy, degrade gracefully. A folder is reported as registered,
or as healthy, only after this process has listed it and read a file in it. Text rules and ``stat()`` are not enough: a strict
snap, the App Sandbox and plain file modes all let ``stat()`` through for a folder whose contents the process cannot read.

What the remedy is depends on the build:
* a strict snap (``SNAP`` set): a folder the person chose in the app window's Folders view, through the desktop's file chooser
  (XDG Desktop Portal), is readable; a removable drive (``/media``, ``/run/media``, ``/mnt``) is readable once the person allowed the
  optional ``removable-media`` interface (``snap connect <snap>:removable-media``); nothing else of the home folder is;
* the Mac App Store build: see ``desktop_sources._sandbox_refusals`` (the launcher's Folders view);
* every other build runs with the user account's permissions: the operating system's file permissions decide, and on macOS also its
  privacy protection (TCC: Desktop, Documents, Downloads, removable and network volumes, other apps' data), which refuses with EPERM
  where file permissions refuse with EACCES; the words name System Settings › Privacy & Security for it, and the folder's Security
  tab on Windows.
"""
from __future__ import annotations

import errno
import os
import re
import stat
import sys
from typing import Dict, Mapping, Optional

#: How many entries of the folder are looked at for a file to read (the proof needs one).
PROBE_ENTRIES = 64
#: How many files are tried before the folder is called unreadable (one locked file must not refuse a folder of readable ones).
PROBE_FILES = 3

#: Removable media as a strict snap's ``removable-media`` interface names them.
_REMOVABLE = re.compile(r"^/(media|run/media|mnt)(/|$)")
#: A folder the document portal exported to this app (``/run/user/<uid>/doc/<id>/<name>``).
_PORTAL_DOC = re.compile(r"^/run/user/\d+/doc/[^/]+(/|$)")


#: macOS privacy protection (TCC) refuses with EPERM ("Operation not permitted"); file permissions refuse with EACCES.
PRIVACY = "privacy"
#: The check did not finish in time: on macOS, most often because the system is asking the person whether the app may read the folder.
SLOW = "slow"


def _refused(e: OSError, platform: str) -> str:
    return PRIVACY if platform == "darwin" and e.errno == errno.EPERM else "denied"


def verify(path: str, platform: Optional[str] = None) -> Optional[str]:
    """None when this process can list ``path`` and read a file in it (or the folder has no file at its top level to read); otherwise
    ``"denied"`` (the listing or every file tried was refused), ``"privacy"`` (on macOS, refused by its privacy protection) or
    ``"missing"`` (gone)."""
    plat = sys.platform if platform is None else platform
    try:
        it = os.scandir(path)
    except FileNotFoundError:
        return "missing"
    except OSError as e:
        return _refused(e, plat)
    tried = 0
    refused = "denied"
    with it:
        for n, entry in enumerate(it):
            if n >= PROBE_ENTRIES or tried >= PROBE_FILES:
                break
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            tried += 1
            try:
                fd = os.open(entry.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            except OSError as e:
                refused = _refused(e, plat)
                continue
            try:
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    os.read(fd, 1)
                return None
            except OSError:
                continue
            finally:
                os.close(fd)
    return refused if tried else None


def snap_name(env: Optional[Mapping[str, str]] = None) -> str:
    """The snap this process runs in ("" outside a snap)."""
    e = os.environ if env is None else env
    if not (e.get("SNAP") or "").strip():
        return ""
    return (e.get("SNAP_INSTANCE_NAME") or e.get("SNAP_NAME") or "").strip()


def is_removable(path: str) -> bool:
    return bool(_REMOVABLE.match(path or ""))


def is_portal_document(path: str) -> bool:
    return bool(_PORTAL_DOC.match(path or ""))


#: System Settings › Privacy & Security › Files and Folders (macOS 13 and later open it from this URL).
MACOS_PRIVACY_SETTINGS = "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders"


def explain(path: str, code: str = "denied", env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> Dict[str, object]:
    """What the person is told about a folder this process cannot read: ``{"message", "remedy": [...]}``. Each remedy is
    ``{"kind": "choose_folder"}`` (the app window's Folders view, the desktop's file chooser) or ``{"kind": "command", "command": ...}``
    (exact instructions where the app itself cannot change the permission), ``{"kind": "open_settings", "url": ...}`` (macOS privacy
    settings) or ``{"kind": "permissions"}`` (the operating system's own)."""
    plat = sys.platform if platform is None else platform
    window = "the Agentic Apps window"
    choose = (f"In {window}, choose Folders, then Choose folder…, and pick this folder (or a folder that holds it). "
              "Then press Connect & scan again.")
    if code == SLOW:
        if plat == "darwin":
            return {"message": ("macOS is asking whether the app may read this folder, or the folder is slow to answer. If a macOS prompt is "
                                "open, choose Allow, then press Connect & scan again. If you chose Don't Allow, open System Settings › Privacy & "
                                "Security › Files and Folders and turn on access for Agentic Apps (for a folder outside Desktop, Documents and "
                                "Downloads, or on another drive: Full Disk Access), then quit and reopen the app."),
                    "remedy": [{"kind": "open_settings", "url": MACOS_PRIVACY_SETTINGS}]}
        return {"message": ("The folder did not answer in time: a network or removable drive may be slow or disconnected. Check it, then press "
                            "Connect & scan again."), "remedy": []}
    if is_portal_document(path):
        # the document portal removes a folder's entry when its permission is removed: gone and refused mean the same here
        return {"message": ("This folder was allowed through your desktop's file chooser, but that permission has been removed, so the app "
                            "cannot read it any more. " + choose),
                "remedy": [{"kind": "choose_folder"}]}
    if code == "missing":
        return {"message": "That folder no longer exists, or its drive is not connected. Connect it or choose another folder.", "remedy": []}
    snap = snap_name(env)
    if snap:
        if is_removable(path):
            cmd = f"snap connect {snap}:removable-media"
            return {"message": ("This app is a confined snap. It can read removable drives only after you allow it: run "
                                f"`{cmd}` in a terminal (or turn on \"Read/write files on removable storage devices\" for this app in your "
                                f"desktop's app permissions), then press Connect & scan again. Or, in {window}, choose Folders, then "
                                "Choose folder…, and pick this folder."),
                    "remedy": [{"kind": "command", "command": cmd}, {"kind": "choose_folder"}]}
        return {"message": ("This app is a confined snap: it can read only the folders you choose for it, not your whole home folder. " + choose),
                "remedy": [{"kind": "choose_folder"}]}
    if code == PRIVACY:
        return {"message": ("macOS privacy protection stopped the app from reading this folder. Open System Settings › Privacy & Security › "
                            "Files and Folders and turn on access for Agentic Apps (for a folder outside Desktop, Documents and Downloads, "
                            "or on another drive: Full Disk Access). Then quit and reopen the app and press Connect & scan again."),
                "remedy": [{"kind": "open_settings", "url": MACOS_PRIVACY_SETTINGS}]}
    if plat.startswith("win"):
        return {"message": ("The app cannot read this folder: Windows denied your user account access to it. In File Explorer, right-click "
                            "the folder, choose Properties › Security and give your account Read permission (or ask the folder's owner or "
                            "an administrator), or choose another folder. Then press Connect & scan again."),
                "remedy": [{"kind": "permissions"}]}
    return {"message": ("The app cannot read this folder: your operating system denied it access (the folder or its files are not readable "
                        "by your user account). Change the folder's permissions, or choose another folder. Then press Connect & scan again."),
            "remedy": [{"kind": "permissions"}]}
