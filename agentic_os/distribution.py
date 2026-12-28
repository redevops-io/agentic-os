"""Which distribution of the desktop sidecar this process belongs to.

The Mac App Store build of the desktop app (``mas``) freezes the sidecar with a PyInstaller runtime hook
(``packaging/pyi_rth_mas_distribution.py``, added by ``packaging/redevops-sidecar.spec`` when ``SIDECAR_FLAVOUR=mas``)
that sets ``AGENTIC_OS_DISTRIBUTION=mas`` before any application code runs. Every other build (the Developer ID DMG,
Windows, Linux, the snap, a source checkout) leaves it unset and keeps its behaviour.

The Store build contacts no service on its own initiative: built-in third-party or vendor endpoints that a default
build falls back to are not used there, and the user names every endpoint (privacy answer "Data Not Collected").
"""
from __future__ import annotations

import os
import plistlib
import re
import sys
from pathlib import Path
from typing import Dict, Optional

DISTRIBUTION_ENV = "AGENTIC_OS_DISTRIBUTION"
MAC_APP_STORE = "mas"
# The name of the Mac App Store record and bundle (``productName`` of deploy/launcher/src-tauri/tauri.mas.conf.json; App Review
# Guideline 2.3.8). Pages the Store build's sidecar serves name the app this way, not by the default build's product name.
STORE_NAME = "rAIls Apps"
_IDENTIFIER = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_APPLE_VERSION = re.compile(r"^[0-9]{1,9}(\.[0-9]{1,9}){0,2}$")
_MAX_INFO_PLIST = 256 * 1024


def is_mac_app_store() -> bool:
    """True in the Mac App Store build of the sidecar."""
    return os.environ.get(DISTRIBUTION_ENV, "").strip().lower() == MAC_APP_STORE


def builtin_endpoint(url: str) -> str:
    """``url`` (a built-in default endpoint) in every build except the Mac App Store one, where it is ``""``.

    An empty endpoint means "not configured": the caller degrades as it does for any missing endpoint."""
    return "" if is_mac_app_store() else url


def store_identity(executable: Optional[str] = None) -> Dict[str, str]:
    """The Mac App Store build's own name, bundle identifier, version and build number; ``{}`` in every other build.

    The About record is shared with the default build and names that build's product, identifier and version. The Store app's
    values are in its Info.plist (CFBundleIdentifier, CFBundleShortVersionString, CFBundleVersion): the sidecar is
    ``<App>.app/Contents/MacOS/redevops-sidecar``, so the file is ``../Info.plist`` from the executable. A value that is missing or
    not of the form Apple requires is ``""``; an unreadable file gives the name only."""
    if not is_mac_app_store():
        return {}
    out = {"name": STORE_NAME, "bundle_identifier": "", "version": "", "build": ""}
    try:
        path = Path(executable or sys.executable).resolve().parent.parent / "Info.plist"
        with open(path, "rb") as fh:
            raw = fh.read(_MAX_INFO_PLIST + 1)
        info = plistlib.loads(raw) if len(raw) <= _MAX_INFO_PLIST else {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        info = {}
    if not isinstance(info, dict):
        info = {}
    for key, plist_key, rx in (("bundle_identifier", "CFBundleIdentifier", _IDENTIFIER),
                               ("version", "CFBundleShortVersionString", _APPLE_VERSION),
                               ("build", "CFBundleVersion", _APPLE_VERSION)):
        v = info.get(plist_key)
        if isinstance(v, str) and len(v) <= 100 and rx.match(v):
            out[key] = v
    return out
