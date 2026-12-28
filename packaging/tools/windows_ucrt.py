#!/usr/bin/env python3
"""Leave the Universal C Runtime out of the Windows on Arm64 sidecar (finding W-ARM-1).

PyInstaller collects `ucrtbase.dll` and the `api-ms-win-*.dll` API-set forwarders from wherever the build host's library search finds
them (its `_win_includes` list in PyInstaller/depend/dylib.py). On the x64 runner (windows-2022) that is the Windows SDK's
redistributable folder: the shipped copies are byte-identical to c/Redist/10.0.26100.0/ucrt/DLLs/x64 of Microsoft.Windows.SDK.CPP
10.0.26100.1742, which packaging/notices/components.json records with Microsoft's texts. On the Arm64 runner (windows-11-arm) they
are not: desktop 0.1.12 prebuild run 52016459056 shipped ucrtbase.dll 10.0.26100.10248 (sha256 99453d3c...) and 39 forwarders
10.0.26100.9457, while the SDK's Arm64 redistributable folder (Microsoft.Windows.SDK.CPP 10.0.26100.9457) holds only a ucrtbase.dll
10.0.26100.9457 with another sha256 (aa199898...) and no forwarders at all, and the PSF's pythonarm64 3.12.10 package carries none of
them. Those copies come from the build host's own Windows installation, for which no redistribution basis is recorded.

They are never used: Windows on Arm64 is Windows 10 or later, where the Universal CRT is an operating-system component and "the
Universal CRT in the system directory is always used, even if an application includes an application-local copy" (Microsoft,
"Universal CRT deployment", Local deployment). PyInstaller's own comment on the same list says so. Leaving them out changes nothing
the app loads and removes components whose redistribution is unresolved. x64 and every other platform keep their archive unchanged.

Used from packaging/redevops-sidecar.spec; standard library only.
"""
from __future__ import annotations

import re

UCRT_DLL = re.compile(r"(?:ucrtbase|api-ms-win-[A-Za-z0-9_.\-]+)\.dll", re.IGNORECASE)
ARM64_PLATFORM = "win-arm64"


def _base(name) -> str:
    return str(name).replace("\\", "/").rsplit("/", 1)[-1]


def is_ucrt(name) -> bool:
    """Is this archive name (or path) a Universal CRT file: ucrtbase.dll or an api-ms-win-*.dll forwarder?"""
    return bool(UCRT_DLL.fullmatch(_base(name)))


def drop_ucrt(binaries, platform: str):
    """`binaries` (PyInstaller TOC entries: (dest_name, src_name, typecode)) without the Universal CRT when `platform` is win-arm64
    (sysconfig.get_platform() of the build interpreter), as a new list in the same order; for every other platform `binaries` itself,
    untouched and not even read."""
    if platform != ARM64_PLATFORM:
        return binaries
    return [e for e in binaries if not is_ucrt(e[0])]
