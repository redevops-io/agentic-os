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

DISTRIBUTION_ENV = "AGENTIC_OS_DISTRIBUTION"
MAC_APP_STORE = "mas"


def is_mac_app_store() -> bool:
    """True in the Mac App Store build of the sidecar."""
    return os.environ.get(DISTRIBUTION_ENV, "").strip().lower() == MAC_APP_STORE


def builtin_endpoint(url: str) -> str:
    """``url`` (a built-in default endpoint) in every build except the Mac App Store one, where it is ``""``.

    An empty endpoint means "not configured": the caller degrades as it does for any missing endpoint."""
    return "" if is_mac_app_store() else url
