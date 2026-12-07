"""The sealed blind set, kept out by identity: what is read and written is compared by (st_dev, st_ino), never by its name.

A name can be an alias of the sealed set: another letter case on a case-insensitive filesystem, a firmlink (/System/Volumes/Data/...), a
symbolic link, a hard link, or a folder swapped between a check and a copy. So:

* the sealed roots are known by their identity (stat of the root, and of each of its ancestors). The sealed set's contents are never listed
  or opened: nothing inside it is needed to keep it out;
* a pack, the output directory and every ancestor of each are refused when any of them IS a sealed root (by identity), and a pack or output
  that CONTAINS a sealed root (it is one of the root's ancestors) is refused too;
* a pack is read through directory descriptors (openat with O_NOFOLLOW): no symbolic link is followed at any depth, so the chain from the
  checked pack root down to each file is exactly the chain that was checked; every opened directory and file is checked again by fstat;
* a file with more than one hard link is refused (it may be a sealed file under another name), and so is anything that is not a plain
  directory or regular file;
* the copy is made file by file (O_CREAT | O_EXCL | O_NOFOLLOW), and the written tree is walked again afterwards with the same checks.

Where the platform has no directory descriptors (Windows), each entry is lstat-ed, opened, and its fstat identity compared with the lstat.
"""
from __future__ import annotations

import os
import stat

NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRFLAG = getattr(os, "O_DIRECTORY", 0)
BINARY = getattr(os, "O_BINARY", 0)
FD_WALK = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and NOFOLLOW != 0


class Refused(SystemExit):
    """A pack, folder or output directory this harness will not read or write."""


def ident(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino)


def _chain(path: str):
    """The path and each of its ancestors, as written (not resolved: each one is stat-ed, which resolves aliases to their identity)."""
    p = os.path.abspath(path)
    while True:
        yield p
        up = os.path.dirname(p)
        if up == p:
            return
        p = up


class Guard:
    def __init__(self, roots):
        self.roots = [os.path.abspath(os.path.expanduser(r)) for r in roots if r]
        self.sealed = set()          # identity of each sealed root
        self.around = set()          # identity of each ancestor of a sealed root (a folder that contains the sealed set)
        for r in self.roots:
            try:
                self.sealed.add(ident(os.stat(r)))
            except FileNotFoundError:
                continue             # not on this machine: nothing to keep out
            for a in list(_chain(r))[1:]:
                self.around.add(ident(os.stat(a)))

    # ── paths ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def check_path(self, path: str, what: str, *, may_contain_ancestors: bool = False) -> None:
        """Refuse a path that is a sealed root, lies inside one (any ancestor is a sealed root) or contains one."""
        first = True
        for p in _chain(path):
            try:
                st = os.stat(p)
            except FileNotFoundError:
                first = False
                continue
            if ident(st) in self.sealed:
                raise Refused(f"refused: {what} {path} is, or is inside, the sealed blind set")
            if first and ident(st) in self.around and not may_contain_ancestors:
                raise Refused(f"refused: {what} {path} contains the sealed blind set")
            first = False

    def check_st(self, st: os.stat_result, where: str, *, directory: bool) -> None:
        if ident(st) in self.sealed or ident(st) in self.around:
            raise Refused(f"refused: {where} is the sealed blind set or contains it")
        if directory:
            if not stat.S_ISDIR(st.st_mode):
                raise Refused(f"refused: {where} is not a plain directory")
        else:
            if not stat.S_ISREG(st.st_mode):
                raise Refused(f"refused: {where} is not a regular file")
            if st.st_nlink != 1:
                raise Refused(f"refused: {where} has {st.st_nlink} hard links (it may be a sealed file under another name)")

    # ── reading a pack ──────────────────────────────────────────────────────────────────────────────────────────────────────
    def open_root(self, path: str):
        """A handle on a pack root that was checked: a directory descriptor where the platform has them, else the path."""
        self.check_path(path, "the pack")
        if os.path.islink(path):
            raise Refused(f"refused: the pack {path} is a symbolic link")
        if FD_WALK:
            try:
                fd = os.open(path, os.O_RDONLY | DIRFLAG | NOFOLLOW)
            except OSError as e:
                raise Refused(f"refused: the pack {path} cannot be opened as a directory ({e.strerror})") from None
            self.check_st(os.fstat(fd), path, directory=True)
            return Handle(self, fd, path)
        st = os.lstat(path)
        self.check_st(st, path, directory=True)
        return Handle(self, None, path)


class Handle:
    """A checked directory of a pack. Children are opened relative to it without following links."""

    def __init__(self, guard: Guard, fd, path: str):
        self.g, self.fd, self.path = guard, fd, path

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def _where(self, name: str) -> str:
        return os.path.join(self.path, name)

    def exists_dir(self, name: str) -> bool:
        try:
            st = os.stat(name, dir_fd=self.fd, follow_symlinks=False) if self.fd is not None else os.lstat(self._where(name))
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(st.st_mode):
            raise Refused(f"refused: {self._where(name)} is a symbolic link")
        return stat.S_ISDIR(st.st_mode)

    def sub(self, name: str) -> "Handle":
        where = self._where(name)
        if self.fd is not None:
            try:
                fd = os.open(name, os.O_RDONLY | DIRFLAG | NOFOLLOW, dir_fd=self.fd)
            except OSError as e:
                raise Refused(f"refused: {where} cannot be opened as a plain directory ({e.strerror})") from None
            self.g.check_st(os.fstat(fd), where, directory=True)
            return Handle(self.g, fd, where)
        st = os.lstat(where)
        if stat.S_ISLNK(st.st_mode):
            raise Refused(f"refused: {where} is a symbolic link")
        self.g.check_st(st, where, directory=True)
        self.g.check_path(where, "a pack folder", may_contain_ancestors=False)
        return Handle(self.g, None, where)

    def names(self) -> list:
        return sorted(os.listdir(self.fd if self.fd is not None else self.path))

    def kind(self, name: str) -> str:
        st = os.stat(name, dir_fd=self.fd, follow_symlinks=False) if self.fd is not None else os.lstat(self._where(name))
        if stat.S_ISLNK(st.st_mode):
            raise Refused(f"refused: {self._where(name)} is a symbolic link")
        if stat.S_ISDIR(st.st_mode):
            return "dir"
        if stat.S_ISREG(st.st_mode):
            return "file"
        raise Refused(f"refused: {self._where(name)} is neither a plain directory nor a regular file")

    def read(self, name: str) -> bytes:
        where = self._where(name)
        if self.fd is not None:
            try:
                fd = os.open(name, os.O_RDONLY | NOFOLLOW | BINARY, dir_fd=self.fd)
            except OSError as e:
                raise Refused(f"refused: {where} cannot be opened as a regular file ({e.strerror})") from None
        else:
            before = os.lstat(where)
            if stat.S_ISLNK(before.st_mode):
                raise Refused(f"refused: {where} is a symbolic link")
            fd = os.open(where, os.O_RDONLY | BINARY)
            if ident(os.fstat(fd)) != ident(before):
                os.close(fd)
                raise Refused(f"refused: {where} changed between its check and its read")
        try:
            self.g.check_st(os.fstat(fd), where, directory=False)
            chunks = []
            while True:
                b = os.read(fd, 1 << 20)
                if not b:
                    break
                chunks.append(b)
            return b"".join(chunks)
        finally:
            os.close(fd)

    def copy_to(self, dst: str) -> list:
        """Copy this directory's tree, file by file, into dst (which must not exist yet). Returns the top-level names."""
        os.makedirs(dst)
        for name in self.names():
            k = self.kind(name)
            if k == "dir":
                with self.sub(name) as h:
                    h.copy_to(os.path.join(dst, name))
            else:
                write_new(os.path.join(dst, name), self.read(name))
        return self.names()


def write_new(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | BINARY, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def recheck_tree(guard: Guard, root: str) -> int:
    """Walk a written tree again: plain folders and single-link regular files only, none of them the sealed set or inside it."""
    guard.check_path(root, "the output")
    n = 0
    for d, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            p = os.path.join(d, name)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                raise Refused(f"refused: {p} in the output is a symbolic link")
            guard.check_st(st, p, directory=name in dirs)
            n += 1
    return n
