#!/usr/bin/env python3
"""Inventory of the operating-system files inside a BUILT AppImage or snap: every file, the Ubuntu package (exact version, architecture,
source package and source version) it came from, and the licence notice that ships for that package. Standard library only.

  linux_bundle_inventory.py scan --artifact FILE --kind appimage|snap --arch amd64|arm64 --first-party-deb APP.deb
                                 (--resolver host [--dpkg-root /] | --resolver debs --debs DIR) --out INVENTORY.json [--root EXTRACTED_DIR]
  linux_bundle_inventory.py check --inventory INVENTORY.json [--artifact FILE]       the gate's rules on one inventory (exit 1 on a problem)

The inventory is made FROM THE ARTIFACT, never from a hand list: the AppImage's squashfs (behind its type2 runtime) or the snap's squashfs is
unpacked and every regular file and symbolic link in it is attributed, so the inventory follows whatever the bundler or snapcraft put in:

  first-party  the same path in the application's own .deb (the payload every Linux artifact is made from) with the same bytes, or the same
               ELF build ID (the AppImage bundler rewrites the run path of the binaries it copies); or, for a copied icon, the same bytes
  package      a file of an Ubuntu package. --resolver host (the AppImage, built on the runner): the package database of THIS machine
               (/var/lib/dpkg/info/*.list and status, the files `dpkg -S` reads), matched by the file's bytes or, for an ELF file, its build
               ID (which the bundler's run-path rewrite keeps); the flattened AppImage layout is matched by file name. --resolver debs (the snap):
               the .deb files snapcraft staged (parts/<part>/stage_packages), matched by path, then bytes or build ID; a staged TEXT file that
               snapcraft rewrote (shebangs, pkg-config prefixes) matches by path only and says so; an ELF file never does.
  generated    a cache the bundler builds from packaged files (gdk-pixbuf loaders.cache, GTK immodules.cache, compiled GSettings schemas)
  tool         a file the bundling tool itself adds (packaging/source-offer/linux-bundle-tools.json: the AppImage runtime, AppRun and the
               linuxdeploy GTK hook), with its licence and source. The snap's meta/ files and its command-chain scripts are written by snapcraft at
               pack time (four-line shims that source the gnome content snap's own scripts at run time) and are listed as generated
  unresolved   anything else. `check` refuses an inventory with an unresolved file, a package without its exact version and source version,
               a package or tool without a licence notice in the artifact, or a package that packaging/source-offer/linux-bundle-tools.json
               lists as not to be shipped (shipping files, or named in a snap's staged-packages record). A snap's staged-packages record whose
               first line is STAGED_RECORD_MARKER (packaging/sbom/prime_record.py, after the gnome extension's gpu cleanup) must match what ships
               both ways, and so must its package notice copies; with --resolver debs the record must be such a one.

Exit codes: 0 written / passed; 1 the inventory has problems (it is still written, so the problems can be read); 2 usage or unreadable input.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

SCHEMA = "redevops.linux-bundle-inventory/1"
HERE = Path(__file__).resolve().parent
TOOLS_FILE = HERE.parent / "source-offer" / "linux-bundle-tools.json"
KINDS = ("appimage", "snap")
ARCHES = {"amd64": "x86_64-linux-gnu", "arm64": "aarch64-linux-gnu"}
#: first line of a snap's staged-packages record whose rows are exactly the staged packages that ship files (packaging/sbom/prime_record.py)
STAGED_RECORD_MARKER = "# rows: the staged packages that ship files in this snap, after the gpu cleanup (packaging/sbom/prime_record.py)"


class Refused(Exception):
    pass


# ── ELF ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def elf_info(data: bytes):
    """{build_id, soname, needed} of an ELF file, or None if `data` is not one. Reads the program headers only (PT_DYNAMIC, PT_NOTE),
    which is what the dynamic loader reads; a malformed file gives None rather than an exception."""
    if data[:4] != b"\x7fELF" or len(data) < 64:
        return None
    try:
        c64, E = data[4] == 2, ("<" if data[5] == 1 else ">")
        if c64:
            phoff, = struct.unpack_from(E + "Q", data, 0x20)
            phentsize, phnum = struct.unpack_from(E + "HH", data, 0x36)
        else:
            phoff, = struct.unpack_from(E + "I", data, 0x1C)
            phentsize, phnum = struct.unpack_from(E + "HH", data, 0x2A)
        segs = []
        for i in range(phnum):
            o = phoff + i * phentsize
            if c64:
                p_type, _flags, p_offset, p_vaddr, _paddr, p_filesz = struct.unpack_from(E + "IIQQQQ", data, o)
            else:
                p_type, p_offset, p_vaddr, _paddr, p_filesz = struct.unpack_from(E + "IIIII", data, o)
            segs.append((p_type, p_offset, p_vaddr, p_filesz))

        def v2o(v):
            for t, off, va, sz in segs:
                if t == 1 and va <= v < va + sz:
                    return v - va + off
            return None

        def notes(off, sz):
            k = off
            while k + 12 <= min(off + sz, len(data)):
                nsz, dsz, ntype = struct.unpack_from(E + "III", data, k)
                name = data[k + 12:k + 12 + nsz]
                d0 = k + 12 + ((nsz + 3) & ~3)
                if ntype == 3 and name == b"GNU\0" and 0 < dsz <= 64 and d0 + dsz <= len(data):
                    return data[d0:d0 + dsz].hex()
                k = d0 + ((dsz + 3) & ~3)
            return None

        # the build ID: from the SHT_NOTE sections first (patchelf, which the AppImage bundler runs on every binary it copies, can move
        # the note and leave the PT_NOTE segment pointing at filler), then from the PT_NOTE segments
        build_id, soname, needed = None, None, []
        if c64:
            shoff, = struct.unpack_from(E + "Q", data, 0x28)
            shentsize, shnum = struct.unpack_from(E + "HH", data, 0x3A)
        else:
            shoff, = struct.unpack_from(E + "I", data, 0x20)
            shentsize, shnum = struct.unpack_from(E + "HH", data, 0x2E)
        if shoff and shentsize and shoff + shentsize * shnum <= len(data):
            for i in range(shnum):
                o = shoff + i * shentsize
                if c64:
                    _n, sh_type, _f, _a, sh_offset, sh_size = struct.unpack_from(E + "IIQQQQ", data, o)
                else:
                    _n, sh_type, _f, _a, sh_offset, sh_size = struct.unpack_from(E + "IIIIII", data, o)
                if sh_type == 7 and build_id is None:
                    build_id = notes(sh_offset, sh_size)
        for t, off, _va, sz in segs:
            if t == 4 and build_id is None:                              # PT_NOTE
                build_id = notes(off, sz)
            elif t == 2:                                                 # PT_DYNAMIC
                ents, strtab = [], None
                step, fmt = (16, E + "qQ") if c64 else (8, E + "iI")
                for k in range(off, off + sz, step):
                    tag, val = struct.unpack_from(fmt, data, k)
                    if tag == 0:
                        break
                    ents.append((tag, val))
                    if tag == 5:
                        strtab = v2o(val)
                if strtab is not None:
                    def s(x):
                        return data[strtab + x:data.index(b"\0", strtab + x)].decode("utf-8", "replace")
                    needed = [s(v) for tag, v in ents if tag == 1]
                    sonames = [s(v) for tag, v in ents if tag == 14]
                    soname = sonames[0] if sonames else None
        return {"build_id": build_id, "soname": soname, "needed": needed}
    except (struct.error, ValueError, IndexError):
        return None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ── the artifact ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def appimage_offset(head: bytes) -> int:
    """Where the squashfs starts in an AppImage: the end of its runtime's ELF section headers (what the type2 runtime itself computes)."""
    if head[:4] != b"\x7fELF" or head[4] != 2:
        raise Refused("not a 64-bit ELF AppImage runtime")
    E = "<" if head[5] == 1 else ">"
    shoff, = struct.unpack_from(E + "Q", head, 0x28)
    shentsize, shnum = struct.unpack_from(E + "HH", head, 0x3A)
    return shoff + shentsize * shnum


def runtime_facts(path: Path) -> dict:
    """The AppImage runtime in front of the squashfs: its bytes' sha256 and the type2-runtime commit and squashfuse version it names."""
    with open(path, "rb") as f:
        head = f.read(1 << 22)
    off = appimage_offset(head)
    if head[off:off + 4] != b"hsqs":
        raise Refused("no squashfs where the AppImage runtime ends")
    rt = head[:off]
    commit = re.search(rb"https://github\.com/AppImage/type2-runtime/commit/([0-9a-f]{7,40})", rt)
    sqf = re.search(rb"squashfuse (\d+\.\d+\.\d+)", rt)
    return {"offset": off, "sha256": sha256_bytes(rt), "size": off,
            "type2_runtime_commit": commit.group(1).decode() if commit else None,
            "squashfuse_version": sqf.group(1).decode() if sqf else None}


def unsquash(path: Path, offset: int, dest: Path) -> None:
    exe = shutil.which("unsquashfs")
    if not exe:
        raise Refused("unsquashfs (squashfs-tools) is needed to open the artifact")
    r = subprocess.run([exe, "-no-progress", "-no-xattrs", "-o", str(offset), "-d", str(dest), str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise Refused(f"unsquashfs failed ({r.returncode}): {r.stderr.strip()[-400:]}")


def walk(root: Path) -> list[dict]:
    """Every regular file and symbolic link under root (relative POSIX paths), with sha256, size and ELF facts."""
    out = []
    for dp, dns, fns in os.walk(root):
        for n in sorted(dns):
            p = Path(dp) / n
            if p.is_symlink():
                out.append({"path": p.relative_to(root).as_posix(), "type": "symlink", "target": os.readlink(p)})
        for n in sorted(fns):
            p = Path(dp) / n
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                out.append({"path": rel, "type": "symlink", "target": os.readlink(p)})
                continue
            data = p.read_bytes()
            e = {"path": rel, "type": "file", "sha256": sha256_bytes(data), "size": len(data)}
            info = elf_info(data)
            if info:
                e["elf"] = True
                if info["build_id"]:
                    e["build_id"] = info["build_id"]
            out.append(e)
    return sorted(out, key=lambda e: e["path"])


# ── .deb files (the application's own, and staged or downloaded Ubuntu packages) ────────────────────────────────────────────────────

def _ar_members(data: bytes):
    if data[:8] != b"!<arch>\n":
        raise Refused("not a .deb (ar) file")
    i = 8
    while i + 60 <= len(data):
        name = data[i:i + 16].decode().strip().rstrip("/")
        size = int(data[i + 48:i + 58].decode().strip())
        yield name, data[i + 60:i + 60 + size]
        i += 60 + size + (size & 1)


def _untar(name: str, blob: bytes) -> tarfile.TarFile:
    if name.endswith(".zst"):
        exe = shutil.which("zstd") or shutil.which("unzstd")
        if not exe:
            raise Refused("a zstd-compressed .deb member needs the zstd tool")
        blob = subprocess.run([exe, "-dc"], input=blob, capture_output=True, check=True).stdout
        return tarfile.open(fileobj=io.BytesIO(blob), mode="r:")
    return tarfile.open(fileobj=io.BytesIO(blob), mode="r:*")


def parse_control(text: str) -> dict:
    out, key = {}, None
    for line in text.splitlines():
        if not line.strip():
            if out:
                break
            continue
        if line[0] in " \t" and key:
            out[key] += "\n" + line.strip()
        elif ":" in line:
            key, _, v = line.partition(":")
            key = key.strip()
            out[key] = v.strip()
    return out


def source_of(fields: dict) -> tuple[str, str]:
    """(source package, source version): the Source field may be absent (same as the package) or carry its own version in parentheses."""
    src, ver = fields.get("Source", "").strip(), fields.get("Version", "")
    m = re.fullmatch(r"(\S+)\s*\((\S+)\)", src)
    if m:
        return m.group(1), m.group(2)
    return (src or fields.get("Package", "")), ver


def read_deb(path: Path) -> dict:
    """{package, version, architecture, source, source_version, files: {path: {sha256, build_id, type, target}}} of one .deb."""
    data = Path(path).read_bytes()
    control, files = None, {}
    for name, blob in _ar_members(data):
        if name.startswith("control.tar"):
            with _untar(name, blob) as t:
                for m in t.getmembers():
                    if m.name.removeprefix("./") == "control":
                        control = parse_control(t.extractfile(m).read().decode("utf-8", "replace"))
        elif name.startswith("data.tar"):
            with _untar(name, blob) as t:
                for m in t.getmembers():
                    rel = m.name.removeprefix("./").lstrip("/")
                    if not rel:
                        continue
                    if m.issym():
                        files[rel] = {"type": "symlink", "target": m.linkname}
                    elif m.islnk():
                        files[rel] = {"type": "hardlink", "target": m.linkname.removeprefix("./").lstrip("/")}
                    elif m.isfile():
                        b = t.extractfile(m).read()
                        info = elf_info(b)
                        files[rel] = {"type": "file", "sha256": sha256_bytes(b), "build_id": (info or {}).get("build_id")}
    if control is None:
        raise Refused(f"{Path(path).name}: no control file")
    for rel, f in list(files.items()):                                 # a hard link has the bytes of its target
        if f["type"] == "hardlink" and files.get(f["target"], {}).get("type") == "file":
            files[rel] = dict(files[f["target"]])
    src, srcver = source_of(control)
    return {"package": control.get("Package"), "version": control.get("Version"), "architecture": control.get("Architecture"),
            "source": src, "source_version": srcver, "files": files}


# ── resolvers ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

class Candidate:
    """One packaged file a bundled file may have come from."""
    __slots__ = ("pkg", "path", "_sha", "_bid", "_loader", "kind")

    def __init__(self, pkg: dict, path: str, sha256=None, build_id=None, loader=None, kind="file"):
        self.pkg, self.path, self._sha, self._bid, self._loader, self.kind = pkg, path, sha256, build_id, loader, kind

    def _load(self):
        if self._loader and self._sha is None:
            data = self._loader()
            if data is not None:
                self._sha = sha256_bytes(data)
                self._bid = (elf_info(data) or {}).get("build_id")
            self._loader = None

    @property
    def sha256(self):
        self._load()
        return self._sha

    @property
    def build_id(self):
        self._load()
        return self._bid


class Index:
    """Packaged files by path and by file name; `match` attributes one bundled file."""

    def __init__(self, name: str):
        self.name, self.by_path, self.by_base, self.packages, self.notices = name, {}, {}, {}, {}
        self.notice_from = {}                     # package -> the package of the same source whose copyright file is its notice (a doc link)
        self.last_ambiguous = []

    def notice_sha256(self, package: str):
        """The sha256 of the package's own usr/share/doc/<package>/copyright (following a doc directory that is a link), or None."""
        f = self.notices.get(package)
        return f() if callable(f) else f

    def add(self, c: Candidate):
        self.by_path.setdefault(c.path, []).append(c)
        self.by_base.setdefault(c.path.rsplit("/", 1)[-1], []).append(c)
        self.packages[(c.pkg["package"], c.pkg["architecture"])] = c.pkg

    def match(self, e: dict, flattened: bool, allow_path_only: bool):
        """(candidate, how) for a bundled regular file, or (None, why)."""
        exact = [c for c in self.by_path.get(e["path"], []) if c.kind == "file"]
        pool = exact + ([c for c in self.by_base.get(e["path"].rsplit("/", 1)[-1], []) if c.kind == "file" and c not in exact] if flattened else [])
        hits = [c for c in pool if c.sha256 == e["sha256"]]
        how = "sha256"
        if not hits and e.get("build_id"):
            hits, how = [c for c in pool if c.build_id and c.build_id == e["build_id"]], "build-id"
        if hits:
            self.last_ambiguous = sorted({f"{c.pkg['package']}={c.pkg['version']}" for c in hits})
            return hits[0], how
        if allow_path_only and exact and not e.get("elf"):           # snapcraft rewrites text files (shebangs, .pc files), never an ELF file
            pkgs = {(c.pkg["package"], c.pkg["version"]) for c in exact}
            if len(pkgs) == 1:
                return exact[0], "path"
        return None, ("no packaged file of that name" if not pool else "no packaged file with the same bytes or build ID")


def host_index(dpkg_root: Path = Path("/"), arch: str = None) -> Index:
    """The package database of this machine: every installed package's file list (what `dpkg -S` searches) and status (what `dpkg-query -W`
    prints). A file is attributed to the package that owns its REAL path (a .so symlink in a -dev package points at the runtime package's file)."""
    admin = dpkg_root / "var" / "lib" / "dpkg"
    status = (admin / "status").read_text(encoding="utf-8", errors="replace")
    pkgs = {}
    for block in status.split("\n\n"):
        f = parse_control(block)
        if not f.get("Package") or "installed" not in f.get("Status", "").split()[-1:]:
            continue
        src, srcver = source_of(f)
        pkgs[(f["Package"], f.get("Architecture"))] = {"package": f["Package"], "version": f.get("Version"), "architecture": f.get("Architecture"),
                                                         "source": src, "source_version": srcver}
    owner, listed = {}, {}
    for lst in sorted((admin / "info").glob("*.list")):
        stem = lst.name[:-5]
        name, _, a = stem.partition(":")
        key = (name, a) if a else next(((n, x) for (n, x) in pkgs if n == name), (name, None))
        pkg = pkgs.get(key)
        if pkg is None:
            continue
        for line in lst.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and line != "/.":
                listed.setdefault(line, pkg)
    idx = Index("host-dpkg")
    root = os.path.realpath(str(dpkg_root)).rstrip("/")
    for (name, _a) in pkgs:
        cp = f"{root}/usr/share/doc/{name}/copyright"
        idx.notices.setdefault(name, (lambda cp=cp: sha256_file(os.path.realpath(cp)) if os.path.isfile(cp) else None))
    def real_rel(full):
        """The path relative to the root after resolving every link on the way (merged /usr: /lib is usr/lib)."""
        return os.path.relpath(os.path.realpath(full), root or "/")

    for p, pkg in listed.items():
        full = root + p
        if not os.path.isfile(full) or os.path.islink(full):
            continue
        rel = real_rel(full)
        if rel in owner:
            continue
        owner[rel] = pkg
        real = os.path.realpath(full)
        idx.add(Candidate(pkg, rel, loader=(lambda real=real: Path(real).read_bytes()), kind="file"))
    # a listed symlink (libfoo.so -> libfoo.so.1.2.3) adds its NAME as a candidate for the real file's package
    for p, pkg in listed.items():
        full = root + p
        if os.path.islink(full):
            real = os.path.realpath(full)
            rrel = real_rel(full)
            rpkg = owner.get(rrel)
            if rpkg is not None and os.path.isfile(real):
                c = Candidate(rpkg, rrel, loader=(lambda real=real: Path(real).read_bytes()), kind="file")
                idx.by_base.setdefault(p.rsplit("/", 1)[-1], []).append(c)
    return idx


def debs_index(paths, notice_paths=()) -> Index:
    """The staged .deb files, by path, bytes and build ID. `notice_paths`: .deb files of packages that are NOT staged, read only for the
    copyright file a staged package's documentation directory links to (Debian policy 12.5: usr/share/doc/<package> may be a link to the
    directory of another binary package of the same source, as libncurses6's is to libtinfo6's); none of their other files is attributed."""
    idx = Index("staged-debs")
    links, contents, owners, doc_owner, source_of_pkg = {}, {}, {}, {}, {}
    notice_only = {}                          # (package, source, source version) -> {path of its documentation: sha256}
    for p in sorted(notice_paths):
        d = read_deb(Path(p))
        doc = f"usr/share/doc/{d['package']}/"
        notice_only.setdefault((d["package"], d["source"], d["source_version"]),
                               {rel: f["sha256"] for rel, f in d["files"].items() if rel.startswith(doc) and f["type"] == "file"})
    for p in sorted(paths):
        d = read_deb(Path(p))
        pkg = {k: d[k] for k in ("package", "version", "architecture", "source", "source_version")}
        source_of_pkg[pkg["package"]] = (pkg["source"], pkg["source_version"])
        for rel, f in d["files"].items():
            if f["type"] == "file" and rel.startswith("usr/share/doc/"):
                doc_owner[rel] = pkg["package"]
        for rel, f in d["files"].items():
            if f["type"] == "file":
                contents[rel] = f["sha256"]
            elif f["type"] == "symlink":
                links[rel] = f["target"]
        idx.notices[pkg["package"]] = None
        for rel, f in d["files"].items():
            if f["type"] == "file":
                idx.add(Candidate(pkg, rel, sha256=f["sha256"], build_id=f["build_id"]))
                owners[rel] = (pkg, f["sha256"], f["build_id"])
            else:
                idx.add(Candidate(pkg, rel, kind="symlink"))
    # a listed symlink (libfoo.so.1 -> libfoo.so.1.2.3) adds its NAME as a candidate for the real file's package: linuxdeploy copies the real
    # file under the name the binaries ask for (the same rule host_index applies)
    for rel in sorted(links):
        cur = rel
        for _ in range(8):
            tgt = links.get(cur)
            if tgt is None:
                break
            cur = tgt.lstrip("/") if tgt.startswith("/") else os.path.normpath(os.path.join(cur.rpartition("/")[0], tgt))
        if cur in owners and cur != rel:
            pkg, sha, bid = owners[cur]
            idx.add(Candidate(pkg, rel, sha256=sha, build_id=bid))

    def doc_sha(name):
        path = f"usr/share/doc/{name}/copyright"
        for _ in range(8):                                             # usr/share/doc/<pkg> may be a link to another package's directory
            if path in contents:
                other = doc_owner.get(path, name)
                if other != name:                                      # only to a package of the same source and source version (policy 12.5)
                    if source_of_pkg.get(other) is None or source_of_pkg.get(other) != source_of_pkg.get(name):
                        return None
                    idx.notice_from[name] = other
                return contents[path]
            parts = path.split("/")                                    # a package that is not staged: its notice-only .deb of the same source
            if len(parts) > 4 and parts[:3] == ["usr", "share", "doc"] and parts[3] != name and name in source_of_pkg:
                got = notice_only.get((parts[3], *source_of_pkg[name]), {}).get(path)
                if got:
                    idx.notice_from[name] = parts[3]
                    return got
            head, _, tail = path.rpartition("/")
            parent = head
            while parent and parent not in links:
                parent = parent.rpartition("/")[0]
            if not parent:
                return None
            tgt = links[parent]
            base = parent.rpartition("/")[0]
            newp = os.path.normpath(os.path.join(base, tgt)).lstrip("/") if not tgt.startswith("/") else tgt.lstrip("/")
            path = newp + path[len(parent):]
        return None
    for name in list(idx.notices):
        idx.notices[name] = doc_sha(name)
    return idx


# ── classification ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def load_tools(path: Path = TOOLS_FILE) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def first_party_index(deb: Path) -> tuple[dict, dict, dict]:
    d = read_deb(deb)
    by_path = {rel: f for rel, f in d["files"].items() if f["type"] == "file"}
    by_sha = {f["sha256"]: rel for rel, f in by_path.items()}
    by_bid = {f["build_id"]: rel for rel, f in by_path.items() if f.get("build_id")}
    return by_path, by_sha, by_bid


def _glob_any(path: str, patterns) -> str | None:
    for p in patterns:
        if fnmatch.fnmatchcase(path, p):
            return p
    return None


def classify(entries: list[dict], kind: str, arch: str, fp: tuple, idx: Index, tools: dict, root: Path | None = None) -> dict:
    """Attribute every entry. Returns the inventory body (without the artifact identity)."""
    fp_path, fp_sha, fp_bid = fp
    spec = tools["kinds"][kind]
    triplet = ARCHES[arch]
    gen_patterns = [g.replace("{triplet}", triplet) for g in spec.get("generated", [])]
    tool_by_pattern = [(pat.replace("{triplet}", triplet), t["id"]) for t in spec.get("tools", []) for pat in t.get("files", [])]
    ignore = [g.replace("{triplet}", triplet) for g in spec.get("ignore", [])]
    files_out, packages, unresolved = [], {}, []
    flattened = kind == "appimage"
    present = {e["path"]: e for e in entries}

    def resolve_link(e):
        tgt = e["target"]
        base = e["path"].rsplit("/", 1)[0] if "/" in e["path"] else ""
        p = os.path.normpath(os.path.join(base, tgt)) if not tgt.startswith("/") else tgt.lstrip("/")
        return p

    for e in entries:
        rec = {"path": e["path"], "type": e["type"]}
        if e["type"] == "symlink":
            rec["target"] = e["target"]
            # a link is attributed with whatever it points at inside the artifact; a link out of the artifact (a snap's link into the base) is
            # attributed to the package that ships the same link, else it is a link only (no content is distributed by a link)
            rec["origin"] = "link"
            tgt = resolve_link(e)
            if e["target"].startswith("/") or tgt.startswith(".."):
                rec["outside"] = True                                      # a link into the system (a snap's link into its base): ships no content
            elif root is not None and not (root / tgt).exists():
                rec["dangling"] = True
            files_out.append(rec)
            continue
        rec.update({"sha256": e["sha256"], "size": e["size"]})
        if e.get("build_id"):
            rec["build_id"] = e["build_id"]
        p = e["path"]
        if _glob_any(p, ignore):
            rec["origin"] = "empty-or-ignored"
        elif p in fp_path and fp_path[p]["sha256"] is None:            # an index of the application's install paths only (ubuntu_archive.py)
            rec["origin"], rec["match"] = "first-party", "path"
        elif (p in fp_path and (fp_path[p]["sha256"] == e["sha256"] or (e.get("build_id") and fp_path[p].get("build_id") == e["build_id"]))) \
                or (e.get("build_id") and e["build_id"] in fp_bid and p.rsplit("/", 1)[-1] == fp_bid[e["build_id"]].rsplit("/", 1)[-1]):
            rec["origin"], rec["match"] = "first-party", ("sha256" if fp_path.get(p, {}).get("sha256") == e["sha256"] else "build-id")
        elif e["sha256"] in fp_sha and _glob_any(p, spec.get("first_party_copies", [])):
            rec["origin"], rec["match"], rec["copy_of"] = "first-party", "sha256", fp_sha[e["sha256"]]
        elif _glob_any(p, spec.get("first_party_repo", [])):
            rec["origin"] = "first-party"
            rec["match"] = "repository file"
        elif _glob_any(p, gen_patterns):
            rec["origin"] = "generated"
        elif spec.get("notice_dir") and p.startswith(spec["notice_dir"] + "/"):
            rec["origin"] = "notice"
        elif re.fullmatch(r"usr/share/doc/[^/]+/copyright", p):
            # a package's licence notice: checked below against that package's own copyright file (never attributed by its text alone:
            # many packages share the same copyright text)
            rec["origin"], rec["notice_for"] = "notice", p.split("/")[3]
        elif any(fnmatch.fnmatchcase(p, pat) for pat, _ in tool_by_pattern):
            rec["origin"], rec["tool"] = "tool", next(t for pat, t in tool_by_pattern if fnmatch.fnmatchcase(p, pat))
        else:
            c, how = idx.match(e, flattened, allow_path_only=(idx.name == "staged-debs"))
            if c is None:
                rec["origin"], rec["why"] = "unresolved", how
                unresolved.append(p)
            else:
                rec.update({"origin": "package", "package": c.pkg["package"], "architecture": c.pkg["architecture"], "match": how, "packaged_path": c.path})
                if how != "path" and len(idx.last_ambiguous) > 1:
                    rec["also_in"] = [x for x in idx.last_ambiguous if x != f"{c.pkg['package']}={c.pkg['version']}"]   # same bytes in another package
                k = (c.pkg["package"], c.pkg["architecture"])
                packages.setdefault(k, dict(c.pkg, files=[]))["files"].append(p)
        files_out.append(rec)

    # the licence notice of each package: its /usr/share/doc/<package>/copyright inside the artifact
    def lookup(path):
        """The entry at `path` inside the artifact, following links (of the file and of any directory on the way), or None."""
        for _ in range(16):
            e = present.get(path)
            if e is not None and e["type"] != "symlink":
                return e
            if e is not None:
                path = resolve_link(e)
                continue
            parts = path.split("/")
            for i in range(len(parts) - 1, 0, -1):
                d = present.get("/".join(parts[:i]))
                if d is not None and d["type"] == "symlink":
                    path = resolve_link(d) + "/" + "/".join(parts[i:])
                    break
            else:
                return None
        return None

    # Its own path first, then the copy under 'package_notice_dir' (the snap: packaging/sbom/package_notices.py writes one for every staged package,
    # because the gnome extension's gpu-2404 cleanup deletes from the snap whatever the mesa-2404 content snap lists, documentation included,
    # and every link left dangling). Either way the bytes must be the package's own copyright file, or that of the package of the same source
    # its documentation directory links to.
    copies = spec.get("package_notice_dir")
    for (name, a), pkg in packages.items():
        pkg["notice"] = None
        want = idx.notice_sha256(name)
        found = []
        for path in [f"usr/share/doc/{name}/copyright"] + ([f"{copies}/{name}/copyright"] if copies else []):
            note = lookup(path)
            if note and note.get("type") == "file":
                found.append(path)
                if not (want and want == note["sha256"]):              # a file at either place that is not the notice is refused, not skipped
                    pkg["notice"] = None
                    break
                if pkg["notice"] is None:
                    pkg["notice"] = {"path": path, "sha256": note["sha256"]}
                    if idx.notice_from.get(name):
                        pkg["notice"]["of_package"] = idx.notice_from[name]
        if pkg["notice"] is None and found:
            pkg["notice_problem"] = "the copyright file in the artifact is not the package's own" if want else "the package has no copyright file to compare with"
        pkg["files"].sort()
    tools_used = sorted({r["tool"] for r in files_out if r.get("origin") == "tool"})
    tool_recs = []
    for t in spec.get("tools", []):
        if t["id"] not in tools_used:
            continue
        notice = t.get("notice")
        tool_recs.append({"id": t["id"], "name": t["name"], "licence": t["licence"], "source": t.get("source"),
                          "notice": ({"path": notice, "sha256": present[notice]["sha256"]} if notice and notice in present and present[notice]["type"] == "file" else None),
                          "files": sorted(r["path"] for r in files_out if r.get("tool") == t["id"])})
    return {"files": files_out, "packages": sorted(packages.values(), key=lambda p: (p["package"], p["architecture"] or "")),
            "tools": tool_recs, "unresolved": sorted(unresolved)}


def sources_of(inv: dict) -> list[dict]:
    """The exact source packages the inventory needs, once each."""
    seen = {}
    for p in inv.get("packages", []):
        seen.setdefault((p["source"], p["source_version"]), {"source": p["source"], "version": p["source_version"], "binaries": []})
        seen[(p["source"], p["source_version"])]["binaries"].append(f"{p['package']}={p['version']}")
    return [dict(v, binaries=sorted(set(v["binaries"]))) for _, v in sorted(seen.items())]


def scan(artifact: Path, kind: str, arch: str, first_party_deb: Path, idx: Index, root: Path | None = None, tools: dict | None = None) -> dict:
    tools = tools or load_tools()
    rt = runtime_facts(artifact) if kind == "appimage" else None
    tmp = None
    try:
        if root is None:
            tmp = Path(tempfile.mkdtemp(prefix="bundle-inv-"))
            root = tmp / "root"
            unsquash(artifact, rt["offset"] if rt else 0, root)
        entries = walk(root)
        body = classify(entries, kind, arch, first_party_index(first_party_deb), idx, tools, root)
        record = staged_record(root, tools) if kind == "snap" else None
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    inv = {"schema": SCHEMA,
           "artifact": {"name": artifact.name, "sha256": sha256_file(artifact), "size": artifact.stat().st_size, "kind": kind, "arch": arch},
           "first_party_deb": {"name": first_party_deb.name, "sha256": sha256_file(first_party_deb)},
           "resolver": idx.name, "distribution": tools.get("distribution"), **body}
    if rt:
        inv["runtime"] = rt
    if record is not None:
        inv["staged_record"] = record
    inv["sources"] = sources_of(inv)
    return inv


def staged_record(root: Path, tools: dict):
    """The snap's own record of what it staged (snap/local/record-staged-packages.sh writes it at build time): {path, rows} or None.
    Package versions float with the updates pocket, so the record in the built snap, not snapcraft.yaml, says what was staged."""
    rel = (tools["kinds"]["snap"].get("staged_record") or "")
    f = root / rel if rel else None
    if not f or not f.is_file() or f.is_symlink():
        return None
    lines = f.read_text(encoding="utf-8").splitlines()
    reconciled = bool(lines) and lines[0] == STAGED_RECORD_MARKER
    lines = lines[1:] if reconciled else lines
    head = ["package", "version", "architecture", "source", "source_version"]
    if not lines or lines[0].split("\t") != head:
        return {"path": rel, "rows": [], "malformed": True, "reconciled": reconciled}
    split = [ln.split("\t") for ln in lines[1:] if ln.strip()]
    rows = [dict(zip(head, cells)) for cells in split]
    keys = [(r.get("package"), r.get("architecture")) for r in rows]
    return {"path": rel, "rows": rows, "malformed": any(len(c) != len(head) or not all(c) for c in split) or len(set(keys)) != len(keys),
            "reconciled": reconciled}


# ── the gate's rules on one inventory ───────────────────────────────────────────────────────────────────────────────────────────────

def staged_record_problems(inv: dict, tools: dict) -> list[str]:
    """A snap that carries the staged-packages record, whatever resolved it: every package the inventory attributes files to is a row of the
    record with the same version, architecture and source - the two must agree. With the staged-debs resolver the record is required."""
    a = inv.get("artifact") or {}
    if a.get("kind") != "snap" or not tools["kinds"]["snap"].get("staged_record"):
        return []
    rec = inv.get("staged_record")
    if not rec:                     # required where the build's own staged .debs are the evidence; a snap built before the record existed has none
        return [f"the snap carries no record of its staged packages ({tools['kinds']['snap']['staged_record']})"] if inv.get("resolver") == "staged-debs" else []
    if rec.get("malformed"):
        return [f"{rec['path']}: not the staged-packages table"]
    rows = {(r["package"], r["architecture"]): r for r in rec["rows"]}
    out = []
    if inv.get("resolver") == "staged-debs" and not rec.get("reconciled"):
        # a fresh build: its record is rewritten at prime time to what ships (packaging/sbom/prime_record.py); older snaps keep the one-way rule
        out.append(f"{rec['path']}: not reconciled with what the snap ships (no first line {STAGED_RECORD_MARKER!r})")
    if rec.get("reconciled"):
        shipping = {(p["package"], p.get("architecture")) for p in inv.get("packages") or []}
        for key, r in sorted(rows.items()):
            if key not in shipping:
                out.append(f"{r['package']} {r['version']}: in the snap's staged-packages record, but the snap ships none of its files")
        copies = (tools["kinds"]["snap"].get("package_notice_dir") or "").rstrip("/")
        named = {p["package"] for p in inv.get("packages") or []}
        if copies:
            stray = sorted({f["path"][len(copies) + 1:].split("/")[0] for f in inv.get("files") or []
                            if str(f.get("path", "")).startswith(copies + "/")} - named)
            out += [f"{copies}/{pkg}: a notice copy of a package the snap ships no file of" for pkg in stray]
    for p in inv.get("packages") or []:
        r = rows.get((p["package"], p.get("architecture")))
        if r is None:
            out.append(f"{p['package']} {p.get('version')}: ships files but is not in the snap's staged-packages record")
        elif (r["version"], r["source"], r["source_version"]) != (p.get("version"), p.get("source"), p.get("source_version")):
            out.append(f"{p['package']}: the staged-packages record says {r['version']} (source {r['source']} {r['source_version']}), "
                       f"the staged .deb is {p.get('version')} (source {p.get('source')} {p.get('source_version')})")
    return out


def problems(inv: dict, tools: dict | None = None, artifact_sha256: str | None = None) -> list[str]:
    tools = tools or load_tools()
    out = []
    if inv.get("schema") != SCHEMA:
        return [f"not a {SCHEMA} document"]
    a = inv.get("artifact") or {}
    if a.get("kind") not in KINDS or not re.fullmatch(r"[0-9a-f]{64}", str(a.get("sha256"))):
        out.append("the inventory names no artifact (kind and sha256)")
    if artifact_sha256 and a.get("sha256") != artifact_sha256:
        out.append(f"the inventory is of {str(a.get('sha256'))[:12]}, not of this artifact {artifact_sha256[:12]}")
    for p in inv.get("unresolved") or []:
        out.append(f"{p}: not attributed to a package, the application, the bundling tool or a generated cache")
    out += staged_record_problems(inv, tools)
    denied = {d["package"]: d["why"] for d in tools.get("not_shipped", []) if a.get("kind") in d.get("kinds", KINDS)}
    for p in inv.get("packages") or []:
        label = f"{p.get('package')} {p.get('version')}"
        if not (p.get("package") and p.get("version") and p.get("source") and p.get("source_version") and p.get("architecture")):
            out.append(f"{label}: no exact package version, architecture, source package and source version")
        if not p.get("notice"):
            out.append(f"{label}: no licence notice (usr/share/doc/{p.get('package')}/copyright) in the artifact")
        if p.get("package") in denied:
            out.append(f"{label}: must not be shipped in the {a.get('kind')} ({denied[p['package']]})")
    for r in (inv.get("staged_record") or {}).get("rows") or []:       # the snap's own record must not claim it either
        if r.get("package") in denied:
            out.append(f"{r['package']} {r.get('version')}: listed in the snap's staged-packages record, must not be shipped in the "
                       f"{a.get('kind')} ({denied[r['package']]})")
    for t in inv.get("tools") or []:
        if not t.get("notice"):
            out.append(f"{t.get('name')}: no licence notice in the artifact")
        if not t.get("source"):
            out.append(f"{t.get('name')}: no source")
    if a.get("kind") == "appimage":
        rt = inv.get("runtime") or {}
        want = (tools["kinds"]["appimage"].get("runtime") or {}).get("type2_runtime_commits") or {}
        commit = rt.get("type2_runtime_commit")
        if not commit or not any(full.startswith(commit) for full in want):
            out.append(f"the AppImage runtime (type2-runtime commit {commit}) has no source entry in linux-bundle-tools.json")
        spec = tools["kinds"]["appimage"]
        shipped = {f["path"] for f in inv.get("files") or [] if f.get("type") == "file"}
        for t in (spec.get("runtime") or {}).get("texts", []):
            if f"{spec.get('notice_dir')}/{t['text']}" not in shipped:
                out.append(f"the AppImage runtime part {t['component']}: no licence text {spec.get('notice_dir')}/{t['text']} in the artifact")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--artifact", required=True, type=Path)
    s.add_argument("--kind", required=True, choices=KINDS)
    s.add_argument("--arch", required=True, choices=sorted(ARCHES))
    s.add_argument("--first-party-deb", required=True, type=Path)
    s.add_argument("--resolver", required=True, choices=("host", "debs"))
    s.add_argument("--dpkg-root", type=Path, default=Path("/"))
    s.add_argument("--debs", type=Path, help="directory of the staged .deb files (snapcraft: parts/<part>/stage_packages)")
    s.add_argument("--notice-debs", type=Path, help="directory of .deb files read only for the copyright file a staged package's documentation "
                                                     "directory links to (packaging/sbom/package_notices.py downloads them)")
    s.add_argument("--root", type=Path, help="the artifact already unpacked (otherwise unsquashfs unpacks it)")
    s.add_argument("--tools", type=Path, default=TOOLS_FILE)
    s.add_argument("--out", required=True, type=Path)
    c = sub.add_parser("check")
    c.add_argument("--inventory", required=True, type=Path)
    c.add_argument("--artifact", type=Path)
    c.add_argument("--tools", type=Path, default=TOOLS_FILE)
    a = ap.parse_args(argv)
    try:
        tools = load_tools(a.tools)
        if a.cmd == "scan":
            if a.resolver == "host":
                idx = host_index(a.dpkg_root)
            else:
                if not a.debs or not a.debs.is_dir():
                    raise Refused("--resolver debs needs --debs DIR")
                debs = sorted(a.debs.glob("*.deb"))
                if not debs:
                    raise Refused(f"no .deb files in {a.debs}")
                idx = debs_index(debs, sorted(a.notice_debs.glob("*.deb")) if a.notice_debs and a.notice_debs.is_dir() else ())
            inv = scan(a.artifact, a.kind, a.arch, a.first_party_deb, idx, a.root, tools)
            a.out.parent.mkdir(parents=True, exist_ok=True)
            a.out.write_text(json.dumps(inv, indent=1, sort_keys=True) + "\n", encoding="utf-8")
            probs = problems(inv, tools)
            n = {o: sum(1 for f in inv["files"] if f.get("origin") == o) for o in ("package", "first-party", "generated", "tool", "link", "unresolved")}
            print(f"{a.out.name}: {len(inv['packages'])} packages from {len(inv['sources'])} source packages; files {n}")
        else:
            inv = json.loads(a.inventory.read_text(encoding="utf-8"))
            probs = problems(inv, tools, sha256_file(a.artifact) if a.artifact else None)
    except (Refused, OSError, ValueError, KeyError, struct.error, subprocess.CalledProcessError) as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    for p in probs:
        print(f"PROBLEM: {p}")
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(main())
