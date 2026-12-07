"""The sealed blind set, kept out by identity: what is read and written is compared by (st_dev, st_ino), never by its name.

A name can be an alias of the sealed set: another letter case on a case-insensitive filesystem, a firmlink (/System/Volumes/Data/...), a
symbolic link to it or to a folder inside it, a hard link, or a folder swapped between a check and an open. So:

* the sealed roots are known by their identity (stat of each root). Their contents are never listed or opened. A missing or unstatable
  root stops the run (unless AA_SEALED_ABSENT_OK=1 says the set cannot exist on this machine, as on a CI runner), and so does a
  filesystem that reports zero or unstable inode numbers (identity would mean nothing there);
* a pack or output path is checked along two chains, the path as written and its realpath, each ancestor by identity;
* then the folder is opened (O_DIRECTORY | O_NOFOLLOW) and its real ancestors are walked through descriptors: openat(fd, "..") up to the
  filesystem root, comparing every (dev, ino) with the sealed roots. That walk cannot be raced: it follows what was opened, not a name;
* everything under a pack is read through directory descriptors (openat, O_NOFOLLOW), so no link is followed at any depth; every opened
  folder and file is checked again by fstat; a file with more than one hard link, or anything that is not a plain folder or regular file,
  is refused;
* everything written goes through descriptors of the output folder (mkdirat / openat with O_CREAT | O_EXCL | O_NOFOLLOW), whose own
  ancestors were walked the same way; the written tree is walked again at the end.

Where the platform has no directory descriptors (Windows), each entry is lstat-ed, opened, and its fstat identity compared with the lstat;
the blind set does not exist on those machines (AA_SEALED_ABSENT_OK).
"""
from __future__ import annotations

import os
import stat

NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRFLAG = getattr(os, "O_DIRECTORY", 0)
BINARY = getattr(os, "O_BINARY", 0)
FD_WALK = (os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.mkdir in os.supports_dir_fd and NOFOLLOW != 0
           and DIRFLAG != 0)


class Refused(SystemExit):
    """A pack, folder or output directory this harness will not read or write."""


def ident(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino)


def _chain(path: str):
    p = os.path.abspath(path)
    while True:
        yield p
        up = os.path.dirname(p)
        if up == p:
            return
        p = up


def _stable_inodes(path: str, what: str) -> None:
    """Identity is only meaningful where inode numbers are real and stable."""
    a, b = os.stat(path), os.stat(path)
    if a.st_ino == 0 or ident(a) != ident(b):
        raise Refused(f"refused: the filesystem of {what} {path} reports zero or unstable inode numbers; identity checks would mean nothing")


class Guard:
    def __init__(self, roots, *, absent_ok: bool | None = None):
        if absent_ok is None:            # only a CI runner may say the set cannot exist there
            absent_ok = os.environ.get("AA_SEALED_ABSENT_OK") == "1" and os.environ.get("GITHUB_ACTIONS") == "true"
        self.roots = [os.path.abspath(os.path.expanduser(r)) for r in roots if r]
        self.sealed = set()          # identity of each sealed root
        self.around = set()          # identity of each ancestor of a sealed root (a folder that contains the sealed set)
        for r in self.roots:
            try:
                st = os.stat(r)
            except FileNotFoundError:
                if absent_ok:
                    continue
                raise Refused(f"refused to run: the sealed root {r} is missing or moved; identity checks need it "
                              "(AA_SEALED_ABSENT_OK=1 is honoured only on a CI runner, GITHUB_ACTIONS=true)") from None
            except OSError as e:
                raise Refused(f"refused to run: the sealed root {r} cannot be stat-ed ({e.strerror})") from None
            _stable_inodes(r, "the sealed root")
            self.sealed.add(ident(st))
            for a in list(_chain(os.path.realpath(r)))[1:] + list(_chain(r))[1:]:
                self.around.add(ident(os.stat(a)))

    # ── names ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def check_path(self, path: str, what: str) -> None:
        """Refuse a path that is a sealed root, lies inside one, or contains one: along the path as written and along its realpath."""
        for chain in (_chain(path), _chain(os.path.realpath(path))):
            first = True
            for p in chain:
                try:
                    st = os.stat(p)
                except FileNotFoundError:
                    first = False
                    continue
                if ident(st) in self.sealed:
                    raise Refused(f"refused: {what} {path} is, or is inside, the sealed blind set")
                if first and ident(st) in self.around:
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

    # ── descriptors ────────────────────────────────────────────────────────────────────────────────────────────────────────
    def walk_up(self, fd: int, where: str) -> None:
        """From an open directory, follow ".." through descriptors to the filesystem root; refuse if any of them is a sealed root."""
        cur = os.dup(fd)
        try:
            seen = ident(os.fstat(cur))
            while True:
                if seen in self.sealed:
                    raise Refused(f"refused: {where} lies inside the sealed blind set")
                up = os.open("..", os.O_RDONLY | DIRFLAG, dir_fd=cur)
                os.close(cur)
                cur = up
                nxt = ident(os.fstat(cur))
                if nxt == seen:
                    return
                seen = nxt
        finally:
            os.close(cur)

    def open_dir(self, path: str, what: str) -> int:
        """A checked directory descriptor for path (no link as its last component; real ancestors walked)."""
        self.check_path(path, what)
        try:
            fd = os.open(path, os.O_RDONLY | DIRFLAG | NOFOLLOW)
        except OSError as e:
            raise Refused(f"refused: {what} {path} cannot be opened as a plain directory ({e.strerror})") from None
        try:
            self.check_st(os.fstat(fd), path, directory=True)
            self.walk_up(fd, f"{what} {path}")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def open_root(self, path: str) -> "Handle":
        """A handle on a pack root that was checked."""
        if os.path.islink(path):
            raise Refused(f"refused: the pack {path} is a symbolic link")
        if FD_WALK:
            fd = self.open_dir(path, "the pack")
            _stable_inodes(path, "the pack")
            return Handle(self, fd, path)
        self.check_path(path, "the pack")
        self.check_st(os.lstat(path), path, directory=True)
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

    def _lstat(self, name: str) -> os.stat_result:
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False) if self.fd is not None else os.lstat(self._where(name))

    def exists_dir(self, name: str) -> bool:
        try:
            st = self._lstat(name)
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
        self.g.check_path(where, "a pack folder")
        return Handle(self.g, None, where)

    def names(self) -> list:
        return sorted(os.listdir(self.fd if self.fd is not None else self.path))

    def kind(self, name: str) -> str:
        st = self._lstat(name)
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

    def copy_to(self, dst: "OutDir") -> list:
        """Copy this directory's tree, file by file, into dst (a fresh output folder handle). Returns the top-level names."""
        names = self.names()
        for name in names:
            if self.kind(name) == "dir":
                with self.sub(name) as h, dst.mkdir(name) as d:
                    h.copy_to(d)
            else:
                dst.write(name, self.read(name))
        return names


class OutDir:
    """A folder of the output, written only through its descriptor (or, without descriptors, by checked paths)."""

    def __init__(self, guard: Guard, fd, path: str):
        self.g, self.fd, self.path = guard, fd, path

    @classmethod
    def open(cls, guard: Guard, path: str) -> "OutDir":
        """The output folder. Its parent must exist and pass every check first; only then is the folder itself made (through the parent's
        descriptor), so nothing is created in a place that is refused."""
        if os.path.islink(path):
            raise Refused(f"refused: the output {path} is a symbolic link")
        if not os.path.lexists(path):
            parent, leaf = os.path.split(os.path.abspath(path))
            if not os.path.isdir(parent):
                raise Refused(f"refused: the output's parent {parent} does not exist")
            if FD_WALK:
                pfd = guard.open_dir(parent, "the output's parent")
                try:
                    os.mkdir(leaf, 0o755, dir_fd=pfd)
                finally:
                    os.close(pfd)
            else:
                guard.check_path(parent, "the output's parent")
                os.mkdir(path, 0o755)
        if FD_WALK:
            fd = guard.open_dir(path, "the output")
            _stable_inodes(path, "the output")
            return cls(guard, fd, path)
        guard.check_path(path, "the output")
        return cls(guard, None, path)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def mkdir(self, name: str) -> "OutDir":
        where = os.path.join(self.path, name)
        if self.fd is not None:
            os.mkdir(name, 0o755, dir_fd=self.fd)
            fd = os.open(name, os.O_RDONLY | DIRFLAG | NOFOLLOW, dir_fd=self.fd)
            self.g.check_st(os.fstat(fd), where, directory=True)
            return OutDir(self.g, fd, where)
        os.mkdir(where, 0o755)
        self.g.check_path(where, "an output folder")
        return OutDir(self.g, None, where)

    def write(self, name: str, data: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | BINARY
        fd = os.open(name, flags, 0o644, dir_fd=self.fd) if self.fd is not None else os.open(os.path.join(self.path, name), flags, 0o644)
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
        finally:
            os.close(fd)

    def replace(self, name: str, data: bytes) -> None:
        tmp = name + ".new"
        try:
            if self.fd is not None:
                os.unlink(tmp, dir_fd=self.fd)
            else:
                os.unlink(os.path.join(self.path, tmp))
        except FileNotFoundError:
            pass
        self.write(tmp, data)
        if self.fd is not None:
            os.replace(tmp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        else:
            os.replace(os.path.join(self.path, tmp), os.path.join(self.path, name))

    def remove_tree(self, name: str) -> None:
        """Remove a child folder (without following links: shutil.rmtree with a descriptor where it can)."""
        import shutil
        try:
            st = os.stat(name, dir_fd=self.fd, follow_symlinks=False) if self.fd is not None else os.lstat(os.path.join(self.path, name))
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(st.st_mode):
            raise Refused(f"refused: {os.path.join(self.path, name)} is not a plain folder")
        if self.fd is not None and shutil.rmtree.avoids_symlink_attacks:
            shutil.rmtree(name, dir_fd=self.fd)
        else:
            shutil.rmtree(os.path.join(self.path, name))


def recheck_tree(guard: Guard, root: str) -> int:
    """Walk a written tree again: plain folders and single-link regular files only, none of them the sealed set or inside it."""
    guard.check_path(root, "the output")
    if FD_WALK:
        fd = guard.open_dir(root, "the output")
        os.close(fd)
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
