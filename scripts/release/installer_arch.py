#!/usr/bin/env python3
"""Which operating system and processor a desktop installer is for, read from the installer's own bytes. Python's standard library, plus the
tools that open each format (7-Zip, msitools, squashfs-tools; dpkg-deb or ar). Used by oci_desktop_artifact.py before a GHCR tag is pushed and
after it is read back.

    installer_arch.py inspect FILE...                  one JSON object a line: {"file", "os", "arch", "evidence"}
    installer_arch.py check --tag PLATFORM_TAG FILE... exit 0: every installer is of the tag's os and arch; 1: not (each reason on stderr)

What is read, per format (the program the person runs is what decides, never only the file name):

  .msi        the Summary Information Template (msiinfo suminfo: "x64;1033", "Arm64;1033") AND the PE machine of the launcher and the sidecar it
              installs (msiextract): 0x8664 amd64, 0xAA64 arm64
  -setup.exe  the PE machine of the launcher and the sidecar the NSIS installer carries (7z x). The NSIS stub itself is 32-bit x86 for every
              target, so its own header says nothing about the target
  .deb        the control file's Architecture (amd64, arm64) AND the ELF e_machine of the launcher and the sidecar (62 x86-64, 183 AArch64)
  .AppImage   the ELF e_machine of the AppImage runtime AND of the launcher and the sidecar in its squashfs (unsquashfs -o <end of the runtime>)
  .dmg        the Mach-O CPU type of the app bundle's launcher and sidecar (7z x; arm64 0x0100000C; a universal binary must hold an arm64 slice)

OCI architecture names: amd64, arm64. OCI os names: darwin, windows, linux."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

#: the platform tags of ghcr.io/redevops-io/agentic-apps-desktop and the (os, arch) of their installers
TAG_PLATFORMS = {"macos-arm64": ("darwin", "arm64"), "windows-x64": ("windows", "amd64"), "windows-arm64": ("windows", "arm64"),
                 "linux-amd64": ("linux", "amd64"), "linux-arm64": ("linux", "arm64")}
PE_MACHINES = {0x8664: "amd64", 0xAA64: "arm64", 0x014C: "386", 0x01C4: "arm"}
ELF_MACHINES = {62: "amd64", 183: "arm64", 3: "386", 40: "arm"}
MACHO_CPUS = {0x01000007: "amd64", 0x0100000C: "arm64"}
MSI_TEMPLATES = {"x64": "amd64", "arm64": "arm64", "intel": "386", "intel64": "ia64"}
DEB_ARCHES = {"amd64": "amd64", "arm64": "arm64", "i386": "386", "armhf": "arm"}
#: the programs of the app whose architecture is read inside every installer: the launcher and the sidecar (any name of the launcher a build has had)
LAUNCHERS = ("agentic-r0prime", "agentic-apps-r0-prime", "Agentic Apps R0-prime")
SIDECAR = "redevops-sidecar"
TOOL_TIMEOUT_S = 600


class Unreadable(ValueError):
    """The installer could not be opened or does not say what it is for."""


def pe_machine(head: bytes) -> str:
    """The architecture of a PE (Windows) executable from its first bytes (>= the PE header), or raise Unreadable."""
    if len(head) < 64 or head[:2] != b"MZ":
        raise Unreadable("not a PE executable (no MZ header)")
    off = struct.unpack_from("<I", head, 0x3C)[0]
    if off + 6 > len(head) or head[off:off + 4] != b"PE\0\0":
        raise Unreadable("not a PE executable (no PE signature)")
    m = struct.unpack_from("<H", head, off + 4)[0]
    return PE_MACHINES.get(m, f"unknown PE machine 0x{m:04X}")


def elf_machine(head: bytes) -> str:
    if len(head) < 20 or head[:4] != b"\x7fELF":
        raise Unreadable("not an ELF executable")
    m = struct.unpack_from("<H" if head[5] == 1 else ">H", head, 18)[0]
    return ELF_MACHINES.get(m, f"unknown ELF machine {m}")


def elf_end(head: bytes) -> int:
    """Where an ELF file's own bytes end (the end of its section header table): an AppImage's squashfs starts there."""
    if len(head) < 64 or head[:4] != b"\x7fELF":
        raise Unreadable("not an ELF executable")
    little = head[5] == 1
    if head[4] == 2:                                                       # 64-bit
        shoff, = struct.unpack_from("<Q" if little else ">Q", head, 0x28)
        shentsize, shnum = struct.unpack_from("<HH" if little else ">HH", head, 0x3A)
    else:
        shoff, = struct.unpack_from("<I" if little else ">I", head, 0x20)
        shentsize, shnum = struct.unpack_from("<HH" if little else ">HH", head, 0x2E)
    return shoff + shentsize * shnum


def macho_arches(head: bytes) -> list:
    """The architectures of a Mach-O file: one for a thin binary, each slice of a universal one."""
    if len(head) < 8:
        raise Unreadable("not a Mach-O executable")
    magic_be = struct.unpack_from(">I", head, 0)[0]
    if magic_be in (0xCAFEBABE, 0xCAFEBABF):                               # universal (fat): big-endian header, one entry per slice
        n = struct.unpack_from(">I", head, 4)[0]
        size = 20 if magic_be == 0xCAFEBABE else 32
        if n == 0 or n > 16 or 8 + n * size > len(head):
            raise Unreadable("a universal Mach-O header that cannot be read")
        return [MACHO_CPUS.get(struct.unpack_from(">I", head, 8 + i * size)[0], "unknown") for i in range(n)]
    magic_le = struct.unpack_from("<I", head, 0)[0]
    if magic_le in (0xFEEDFACE, 0xFEEDFACF):
        return [MACHO_CPUS.get(struct.unpack_from("<I", head, 4)[0], "unknown")]
    raise Unreadable("not a Mach-O executable")


def _head(path: Path, n: int = 65536) -> bytes:
    with open(path, "rb") as f:
        return f.read(n)


_REFUSED_LINK = re.compile(r"^ERROR: Dangerous (?:symbolic )?link path was ignored : (.*?) : (.*)$", re.M)


def only_refused_links(returncode: int, output: str) -> bool:
    """True when a 7-Zip run that exited 2 left out nothing but links it refused to create (a disk image's usual /Applications
    shortcut; 7-Zip 23.01 on the CI runner exits 2 for it even with -snld). Same rule as privacy_scan.refused_links: every ERROR line
    is such a link and the error count says so. Anything else is not an opened installer."""
    links = _REFUSED_LINK.findall(output)
    errors = [ln for ln in output.splitlines() if ln.startswith("ERROR")]
    counted = re.search(r"^Sub items Errors: (\d+)", output, re.M)
    return returncode == 2 and bool(links) and len(errors) == len(links) and bool(counted) and int(counted.group(1)) == len(links)


def _run(cmd: list, cwd=None, links_may_be_refused: bool = False) -> str:
    tool = (shutil.which("7zz") or shutil.which("7z")) if cmd[0] == "7z" else shutil.which(cmd[0])     # 7-Zip 2x (7zz) opens every NSIS method
    if tool is None:
        raise Unreadable(f"{cmd[0]} is not installed: the installer cannot be opened")
    r = subprocess.run([tool, *cmd[1:]], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=TOOL_TIMEOUT_S)
    if r.returncode != 0:
        both = (r.stdout + b"\n" + r.stderr).decode("utf-8", "replace")
        if not (links_may_be_refused and only_refused_links(r.returncode, both)):
            raise Unreadable(f"{cmd[0]} exited {r.returncode}: {r.stderr.decode('utf-8', 'replace')[-300:]}")
    return r.stdout.decode("utf-8", "replace")


def _programs(root: Path, exe: str = "") -> dict:
    """{"launcher": path, "sidecar": path} found under an unpacked installer (the first of each; a missing one is absent)."""
    found = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        stem = p.name[: -len(exe)] if exe and p.name.lower().endswith(exe) else p.name
        if "launcher" not in found and stem in LAUNCHERS:
            found["launcher"] = p
        if "sidecar" not in found and stem == SIDECAR:
            found["sidecar"] = p
    return found


def _need_both(found: dict, what: str):
    missing = [k for k in ("launcher", "sidecar") if k not in found]
    if missing:
        raise Unreadable(f"{what}: no {' and no '.join(missing)} inside")


def _one_arch(values: dict, what: str) -> str:
    """The one architecture every reading agrees on, or raise Unreadable naming each reading."""
    got = set(values.values())
    if len(got) != 1:
        raise Unreadable(f"{what}: the readings disagree: {values}")
    return got.pop()


def inspect(path: Path, work: Path | None = None) -> dict:
    """{"file", "os", "arch", "evidence"} of one installer (raise Unreadable when it cannot tell)."""
    name = path.name.lower()
    tmp = Path(tempfile.mkdtemp(prefix="arch-", dir=work))
    try:
        readings: dict = {}
        if name.endswith(".msi"):
            os_ = "windows"
            tpl = ""
            for line in _run(["msiinfo", "suminfo", str(path)]).splitlines():
                if line.strip().lower().startswith("template:"):
                    tpl = line.split(":", 1)[1].strip()
            platform_ = tpl.split(";", 1)[0].strip().lower()
            if platform_ not in MSI_TEMPLATES:
                raise Unreadable(f"the MSI Summary Information Template is {tpl!r}")
            readings[f"MSI Template {tpl}"] = MSI_TEMPLATES[platform_]
            _run(["msiextract", "-C", str(tmp), str(path)])
            found = _programs(tmp, ".exe")
            _need_both(found, path.name)
            for k, p in sorted(found.items()):
                readings[f"{k} {p.name} PE"] = pe_machine(_head(p))
        elif name.endswith(".exe"):
            os_ = "windows"
            _run(["7z", "x", "-y", "-o" + str(tmp), str(path)])
            found = _programs(tmp, ".exe")
            _need_both(found, path.name)
            for k, p in sorted(found.items()):
                readings[f"{k} {p.name} PE"] = pe_machine(_head(p))
        elif name.endswith(".deb"):
            os_ = "linux"
            arch = _deb_field(path, tmp, "Architecture")
            readings[f"deb Architecture {arch}"] = DEB_ARCHES.get(arch, f"unknown deb architecture {arch}")
            _deb_extract(path, tmp / "root")
            found = _programs(tmp / "root")
            _need_both(found, path.name)
            for k, p in sorted(found.items()):
                readings[f"{k} {p.name} ELF"] = elf_machine(_head(p))
        elif name.endswith(".appimage"):
            os_ = "linux"
            head = _head(path)
            readings["AppImage runtime ELF"] = elf_machine(head)
            _run(["unsquashfs", "-q", "-n", "-o", str(elf_end(head)), "-d", str(tmp / "root"), str(path)])
            found = _programs(tmp / "root")
            _need_both(found, path.name)
            for k, p in sorted(found.items()):
                readings[f"{k} {p.name} ELF"] = elf_machine(_head(p))
        elif name.endswith(".dmg"):
            os_ = "darwin"
            _run(["7z", "x", "-y", "-snld", "-o" + str(tmp), str(path)], links_may_be_refused=True)   # the launcher and sidecar must still both be found
            found = {k: p for k, p in _programs(tmp).items() if "/Contents/" in p.as_posix()}
            _need_both(found, path.name)
            for k, p in sorted(found.items()):
                slices = macho_arches(_head(p))
                readings[f"{k} {p.name} Mach-O {'+'.join(slices)}"] = "arm64" if "arm64" in slices else slices[0]   # a universal binary runs natively on arm64
        else:
            raise Unreadable(f"{path.name}: not an installer this check knows (.msi, -setup.exe, .deb, .AppImage, .dmg)")
        return {"file": path.name, "os": os_, "arch": _one_arch(readings, path.name), "evidence": readings}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _deb_members(path: Path, into: Path) -> list:
    """Unpack the ar archive of a .deb (debian-binary, control.tar.*, data.tar.*) into `into`; the member names."""
    into.mkdir(parents=True, exist_ok=True)
    names = []
    with open(path, "rb") as f:
        if f.read(8) != b"!<arch>\n":
            raise Unreadable(f"{path.name}: not a .deb (ar) archive")
        while True:
            h = f.read(60)
            if len(h) < 60:
                break
            n, size = h[:16].decode().strip().rstrip("/"), int(h[48:58].decode().strip())
            if "/" in n or n in ("", ".", ".."):
                raise Unreadable(f"{path.name}: an ar member named {n!r}")
            (into / n).write_bytes(f.read(size))
            names.append(n)
            if size % 2:
                f.read(1)
    return names


def _untar(member: Path, into: Path) -> None:
    import tarfile
    into.mkdir(parents=True, exist_ok=True)
    if member.name.endswith(".zst"):
        raw = member.with_suffix("")
        _run(["zstd", "-q", "-d", "-f", str(member), "-o", str(raw)])
        member = raw
    with tarfile.open(member) as t:
        t.extractall(into, filter="data")


def _deb_field(path: Path, tmp: Path, field: str) -> str:
    names = _deb_members(path, tmp / "ar")
    control = next((n for n in names if n.startswith("control.tar")), None)
    if control is None:
        raise Unreadable(f"{path.name}: no control archive")
    _untar(tmp / "ar" / control, tmp / "control")
    for line in (tmp / "control" / "control").read_text(encoding="utf-8").splitlines():
        if line.lower().startswith(field.lower() + ":"):
            return line.split(":", 1)[1].strip()
    raise Unreadable(f"{path.name}: no {field} in its control file")


def _deb_extract(path: Path, into: Path) -> None:
    ar = into.parent / "ar"
    names = [p.name for p in ar.iterdir()] if ar.is_dir() else _deb_members(path, ar)
    data = next((n for n in names if n.startswith("data.tar")), None)
    if data is None:
        raise Unreadable(f"{path.name}: no data archive")
    _untar(ar / data, into)


def check(tag: str, files: list, work: Path | None = None) -> tuple:
    """([inspect result, ...], problems): every installer is of the tag's os and arch."""
    if tag not in TAG_PLATFORMS:
        return [], [f"{tag}: not a platform tag ({', '.join(TAG_PLATFORMS)})"]
    want_os, want_arch = TAG_PLATFORMS[tag]
    seen, problems = [], []
    for f in files:
        try:
            r = inspect(Path(f), work)
        except (Unreadable, OSError, subprocess.TimeoutExpired) as e:
            problems.append(f"{tag}: {Path(f).name}: its architecture cannot be read: {e}")
            continue
        seen.append(r)
        if (r["os"], r["arch"]) != (want_os, want_arch):
            problems.append(f"{tag}: {r['file']} is for {r['os']}/{r['arch']}, not {want_os}/{want_arch} ({r['evidence']})")
    if not files:
        problems.append(f"{tag}: no installer to read")
    return seen, problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("inspect")
    i.add_argument("files", nargs="+")
    c = sub.add_parser("check")
    c.add_argument("--tag", required=True)
    c.add_argument("files", nargs="*")
    a = ap.parse_args(argv)
    if a.cmd == "inspect":
        bad = 0
        for f in a.files:
            try:
                print(json.dumps(inspect(Path(f)), sort_keys=True))
            except (Unreadable, OSError) as e:
                print(f"{Path(f).name}: {e}", file=sys.stderr)
                bad = 1
        return bad
    seen, problems = check(a.tag, a.files)
    for r in seen:
        print(json.dumps(r, sort_keys=True))
    for p in problems:
        print("ARCHITECTURE REFUSED: " + p, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
