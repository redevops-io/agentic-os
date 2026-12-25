"""Synthetic ELF files, .deb files, dpkg databases and AppImages for the Linux bundle inventory tests. Standard library only."""
from __future__ import annotations

import io
import struct
import tarfile
from pathlib import Path


def elf(build_id: bytes | None = b"\x11" * 20, needed=(), soname=None, payload: bytes = b"", note_in_section_only: bool = False) -> bytes:
    """A minimal little-endian ELF64 shared object: PT_LOAD over the whole file, PT_DYNAMIC (NEEDED/SONAME/STRTAB), PT_NOTE with a GNU build ID
    and one SHT_NOTE section header. note_in_section_only: the PT_NOTE points at filler (what patchelf can leave) and only the section has it."""
    strtab = b"\0"
    offs = []
    for n in list(needed) + ([soname] if soname else []):
        offs.append(len(strtab))
        strtab += n.encode() + b"\0"
    note = b""
    if build_id is not None:
        note = struct.pack("<III", 4, len(build_id), 3) + b"GNU\0" + build_id + b"\0" * ((4 - len(build_id) % 4) % 4)
    ehsize, phentsize, phnum = 64, 56, 3
    ph_off = ehsize
    body_off = ph_off + phentsize * phnum
    str_off = body_off
    note_off = str_off + len(strtab) + (-(str_off + len(strtab)) % 8)
    dyn_off = note_off + len(note) + (-(note_off + len(note)) % 8)
    dyn = b""
    for i, _ in enumerate(needed):
        dyn += struct.pack("<qQ", 1, offs[i])
    if soname:
        dyn += struct.pack("<qQ", 14, offs[len(needed)])
    dyn += struct.pack("<qQ", 5, str_off) + struct.pack("<qQ", 0, 0)
    filler_off = dyn_off + len(dyn)
    filler = b"X" * len(note)
    pay_off = filler_off + len(filler)
    sh_off = pay_off + len(payload) + (-(pay_off + len(payload)) % 8)
    shentsize, shnum = 64, 2
    total = sh_off + shentsize * shnum
    hdr = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"\0" * 8
    hdr += struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, ph_off, sh_off, 0, ehsize, phentsize, phnum, shentsize, shnum, 0)
    ph = struct.pack("<IIQQQQQQ", 1, 5, 0, 0, 0, total, total, 0x1000)
    ph += struct.pack("<IIQQQQQQ", 2, 6, dyn_off, dyn_off, dyn_off, len(dyn), len(dyn), 8)
    pn_off = filler_off if note_in_section_only else note_off
    ph += struct.pack("<IIQQQQQQ", 4, 4, pn_off, pn_off, pn_off, len(note), len(note), 4)
    out = bytearray(hdr + ph)
    out += strtab + b"\0" * (note_off - str_off - len(strtab))
    out += note + b"\0" * (dyn_off - note_off - len(note))
    out += dyn + filler + payload + b"\0" * (sh_off - pay_off - len(payload))
    out += b"\0" * shentsize
    out += struct.pack("<IIQQQQIIQQ", 0, 7, 2, note_off, note_off, len(note), 0, 0, 4, 0)
    assert len(out) == total
    return bytes(out)


def _tar(members: dict) -> bytes:
    """members: {path: bytes | ("link", target)}"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, content in sorted(members.items()):
            ti = tarfile.TarInfo("./" + name)
            if isinstance(content, tuple):
                ti.type, ti.linkname = tarfile.SYMTYPE, content[1]
                t.addfile(ti)
            else:
                ti.size = len(content)
                t.addfile(ti, io.BytesIO(content))
    return buf.getvalue()


def deb(path: Path, package: str, version: str, files: dict, arch: str = "amd64", source: str | None = None) -> Path:
    control = f"Package: {package}\nVersion: {version}\nArchitecture: {arch}\n" + (f"Source: {source}\n" if source else "") + "Description: test\n"
    members = [("debian-binary", b"2.0\n"), ("control.tar.gz", _tar({"control": control.encode()})), ("data.tar.gz", _tar(files))]
    out = b"!<arch>\n"
    for name, data in members:
        out += f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n".encode() + data + (b"\n" if len(data) % 2 else b"")
    path.write_bytes(out)
    return path


def dpkg_root(root: Path, packages: list[dict]) -> Path:
    """A fake root with var/lib/dpkg/{status,info/*.list} and the packages' files. packages: [{package, version, arch, source, files: {path: bytes|("link", t)}}]"""
    admin = root / "var" / "lib" / "dpkg"
    (admin / "info").mkdir(parents=True, exist_ok=True)
    status = []
    for p in packages:
        status.append(f"Package: {p['package']}\nStatus: install ok installed\nArchitecture: {p.get('arch', 'amd64')}\nVersion: {p['version']}\n"
                      + (f"Source: {p['source']}\n" if p.get("source") else ""))
        lines = ["/."]
        for rel, content in p["files"].items():
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, tuple):
                f.symlink_to(content[1])
            else:
                f.write_bytes(content)
            lines.append("/" + rel)
        (admin / "info" / f"{p['package']}:{p.get('arch', 'amd64')}.list").write_text("\n".join(lines) + "\n")
    (admin / "status").write_text("\n".join(status))
    return root


def appimage_runtime(commit: str = "fedfad5", extra: bytes = b"") -> bytes:
    """An ELF64 'runtime' whose section headers end where the squashfs starts, naming a type2-runtime commit and a squashfuse version."""
    strings = f"https://github.com/AppImage/type2-runtime/commit/{commit}\0squashfuse 0.5.2\0".encode() + extra
    sh_off = 64 + len(strings)
    sh_off += -sh_off % 8
    shentsize, shnum = 64, 1
    hdr = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"\0" * 8
    hdr += struct.pack("<HHIQQQIHHHHHH", 2, 62, 1, 0, 0, sh_off, 0, 64, 56, 0, shentsize, shnum, 0)
    body = hdr + strings
    body += b"\0" * (sh_off - len(body))
    return body + b"\0" * shentsize * shnum
