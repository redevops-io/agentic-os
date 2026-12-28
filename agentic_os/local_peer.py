"""Which OS account is on the other end of a loopback TCP connection to the local service?

Used by the sign-in handover (agentic_os/local_capability.py, docs/LOCAL_API_SECURITY.md 4.3): a sign-in transaction is approved
without asking only when the browser's connection provably belongs to the account this service runs as. The answer is one of

* ``True``: the peer socket belongs to a process of this account;
* ``False``: it belongs to another account;
* ``None``: it could not be established (the platform does not say, the lookup is not allowed here, the socket was not found).

Only ``True`` approves anything. ``None`` and ``False`` both fall back to asking the person in the app window, so every failure
of this module fails closed. Nothing here is cached and nothing is logged.

How each system answers, without any extra privilege:

* Linux: ``/proc/net/tcp`` and ``tcp6`` list every socket of this network namespace with the uid that owns it. A strictly confined
  snap may not read them (its AppArmor profile denies it unless ``network-observe`` is connected): ``None``.
* macOS: libproc lists the processes of this account and their sockets. Another account's processes are not visible, so a peer
  that is not found is ``None``. A sandboxed build (Mac App Store) cannot inspect other processes: ``None``.
* Windows: ``GetExtendedTcpTable`` names the process that owns the peer socket and when the socket was made; its token's user
  SID is compared with this process's. A process that cannot be opened, or that started after the socket was made (its id was
  reused after the socket's creator exited), is ``None``.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import struct
import sys
from typing import Iterable, Optional, Tuple

Addr = Tuple[str, int]


def _ip(host: str) -> Optional[ipaddress._BaseAddress]:
    try:
        a = ipaddress.ip_address(host.strip("[]").split("%")[0])
    except ValueError:
        return None
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        return a.ipv4_mapped
    return a


def _same(a: Optional[ipaddress._BaseAddress], b: Optional[ipaddress._BaseAddress]) -> bool:
    return a is not None and b is not None and a == b


# ------------------------------------------------------------------------------------------------------------------ Linux
def _proc_addr(field: str) -> Tuple[Optional[ipaddress._BaseAddress], int]:
    """``0100007F:1F90`` (IPv4) or 32 hex digits (IPv6): each 32-bit word is printed in host byte order."""
    hexaddr, _, hexport = field.partition(":")
    raw = b"".join(int(hexaddr[i:i + 8], 16).to_bytes(4, sys.byteorder) for i in range(0, len(hexaddr), 8))
    try:
        a = ipaddress.ip_address(raw)
    except ValueError:
        return None, -1
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    return a, int(hexport, 16)


def uid_from_proc_net(lines: Iterable[str], peer: Addr, server: Addr) -> Optional[int]:
    """The uid column of the socket whose local end is ``peer`` and remote end is ``server`` (the browser's side)."""
    want_l, want_r = (_ip(peer[0]), int(peer[1])), (_ip(server[0]), int(server[1]))
    for line in lines:
        parts = line.split()
        if len(parts) < 8 or ":" not in parts[1] or parts[0] == "sl":
            continue
        try:
            local, remote, uid = _proc_addr(parts[1]), _proc_addr(parts[2]), int(parts[7])
        except ValueError:
            continue
        if local[1] == want_l[1] and remote[1] == want_r[1] and _same(local[0], want_l[0]) and _same(remote[0], want_r[0]):
            return uid
    return None


def _linux(peer: Addr, server: Addr) -> Optional[bool]:
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path, "r", encoding="ascii", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        uid = uid_from_proc_net(lines, peer, server)
        if uid is not None:
            return uid == os.getuid()
    return None


# ------------------------------------------------------------------------------------------------------------------ macOS
# sys/proc_info.h (identical on arm64 and x86_64): struct socket_fdinfo is 792 bytes; offsets of the fields read below.
_SFI_SIZE = 792
_SOI_KIND = 256
_INSI_FPORT, _INSI_LPORT, _INSI_VFLAG, _INSI_FADDR, _INSI_LADDR = 264, 268, 288, 296, 312
_PROC_UID_ONLY, _PROC_PIDLISTFDS, _PROC_PIDFDSOCKETINFO = 4, 1, 3
_PROX_FDTYPE_SOCKET, _SOCKINFO_TCP, _INI_IPV4 = 2, 2, 1


def _mac_addr(buf: bytes, off: int, vflag: int) -> Optional[ipaddress._BaseAddress]:
    raw = buf[off:off + 16]
    try:
        if vflag & _INI_IPV4:
            return ipaddress.ip_address(raw[12:16])
        a = ipaddress.ip_address(raw)
        return a.ipv4_mapped if a.ipv4_mapped is not None else a
    except ValueError:
        return None


def _macos(peer: Addr, server: Addr) -> Optional[bool]:
    import ctypes
    import ctypes.util
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
        lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    except (OSError, AttributeError):
        return None
    uid = os.getuid()
    n = lib.proc_listpids(_PROC_UID_ONLY, uid, None, 0)
    if n <= 0:
        return None
    pids_buf = (ctypes.c_int * (n // 4 + 256))()
    n = lib.proc_listpids(_PROC_UID_ONLY, uid, pids_buf, ctypes.sizeof(pids_buf))
    want_l, want_r = (_ip(peer[0]), int(peer[1])), (_ip(server[0]), int(server[1]))
    sfi = ctypes.create_string_buffer(_SFI_SIZE)
    for pid in pids_buf[: max(0, n) // 4]:
        if pid <= 0:
            continue
        size = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, None, 0)
        if size <= 0:
            continue
        fds = ctypes.create_string_buffer(size + 8 * 64)
        size = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, fds, len(fds))
        raw_fds = fds.raw[: max(0, size)]
        for i in range(0, len(raw_fds) - 7, 8):
            fd, fdtype = struct.unpack_from("iI", raw_fds, i)
            if fdtype != _PROX_FDTYPE_SOCKET:
                continue
            if lib.proc_pidfdinfo(pid, fd, _PROC_PIDFDSOCKETINFO, sfi, _SFI_SIZE) != _SFI_SIZE:
                continue
            b = sfi.raw
            if struct.unpack_from("i", b, _SOI_KIND)[0] != _SOCKINFO_TCP:
                continue
            fport, lport = (socket.ntohs(v & 0xFFFF) for v in struct.unpack_from("ii", b, _INSI_FPORT))
            if lport != want_l[1] or fport != want_r[1]:
                continue
            vflag = b[_INSI_VFLAG]
            if _same(_mac_addr(b, _INSI_LADDR, vflag), want_l[0]) and _same(_mac_addr(b, _INSI_FADDR, vflag), want_r[0]):
                return True                      # only this account's processes are listed
    return None


# ---------------------------------------------------------------------------------------------------------------- Windows
def _windows(peer: Addr, server: Addr) -> Optional[bool]:
    import ctypes
    from ctypes import wintypes
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    except (OSError, AttributeError):
        return None
    want_l, want_r = (_ip(peer[0]), int(peer[1])), (_ip(server[0]), int(server[1]))
    if want_l[0] is None or want_r[0] is None:
        return None
    v6 = want_l[0].version == 6
    af = socket.AF_INET6 if v6 else socket.AF_INET
    # TCP_TABLE_OWNER_MODULE_CONNECTIONS: like ..._OWNER_PID, plus liCreateTimestamp (FILETIME units), so a process id that was
    # reused after the socket's creator exited is not taken for the owner.
    TCP_TABLE_OWNER_MODULE_CONNECTIONS = 7
    get = iphlpapi.GetExtendedTcpTable
    get.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    get.restype = wintypes.DWORD
    size = wintypes.DWORD(0)
    get(None, ctypes.byref(size), False, af, TCP_TABLE_OWNER_MODULE_CONNECTIONS, 0)
    buf = None
    for _ in range(4):
        buf = ctypes.create_string_buffer(size.value + 8192)
        size = wintypes.DWORD(len(buf))
        if get(buf, ctypes.byref(size), False, af, TCP_TABLE_OWNER_MODULE_CONNECTIONS, 0) == 0:
            break
        buf = None
    if buf is None:
        return None
    raw = buf.raw
    count = struct.unpack_from("I", raw, 0)[0]
    pid = created = None
    # the rows hold a LARGE_INTEGER, so the array starts 8-aligned (offset 8) after the DWORD count
    for i in range(count):
        if v6:          # MIB_TCP6ROW_OWNER_MODULE: 16s I I 16s I I I I q 16Q (192 bytes)
            off = 8 + i * 192
            if off + 64 > len(raw):
                break
            laddr, _ls, lport, raddr, _rs, rport, _st, owner, stamp = struct.unpack_from("<16sII16sIIIIq", raw, off)
            la, ra = ipaddress.ip_address(laddr), ipaddress.ip_address(raddr)
            la = la.ipv4_mapped or la
            ra = ra.ipv4_mapped or ra
        else:           # MIB_TCPROW_OWNER_MODULE: I 4s I 4s I I q 16Q (160 bytes)
            off = 8 + i * 160
            if off + 32 > len(raw):
                break
            _st, laddr, lport, raddr, rport, owner, stamp = struct.unpack_from("<I4sI4sIIq", raw, off)
            la, ra = ipaddress.ip_address(laddr), ipaddress.ip_address(raddr)
        if (socket.ntohs(lport & 0xFFFF) == want_l[1] and socket.ntohs(rport & 0xFFFF) == want_r[1]
                and _same(la, want_l[0]) and _same(ra, want_r[0])):
            pid, created = owner, stamp
            break
    if pid is None or not created:
        return None

    PROCESS_QUERY_LIMITED_INFORMATION, TOKEN_QUERY, TokenUser = 0x1000, 0x0008, 1
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

    def user_sid(process_handle):
        tok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(process_handle, TOKEN_QUERY, ctypes.byref(tok)):
            return None, None
        try:
            need = wintypes.DWORD(0)
            advapi32.GetTokenInformation(tok, TokenUser, None, 0, ctypes.byref(need))
            if need.value == 0:
                return None, None
            tu = ctypes.create_string_buffer(need.value)
            if not advapi32.GetTokenInformation(tok, TokenUser, tu, need, ctypes.byref(need)):
                return None, None
            return tu, ctypes.c_void_p.from_buffer(tu).value     # TOKEN_USER.User.Sid is its first member
        finally:
            kernel32.CloseHandle(tok)

    mine_buf, mine = user_sid(kernel32.GetCurrentProcess())
    if not mine:
        return None
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return None
    try:
        ft = [wintypes.FILETIME() for _ in range(4)]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        if not kernel32.GetProcessTimes(h, *(ctypes.byref(f) for f in ft)):
            return None
        started = (ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime
        if started > created:            # this process started after the socket was made: the id was reused
            return None
        theirs_buf, theirs = user_sid(h)
        if not theirs:
            return None
        return bool(advapi32.EqualSid(mine, theirs))
    finally:
        kernel32.CloseHandle(h)


def peer_is_same_user(peer: Optional[Addr], server: Optional[Addr]) -> Optional[bool]:
    """See the module docstring. Never raises: any error is ``None``."""
    if not peer or not server:
        return None
    try:
        if sys.platform.startswith("linux"):
            return _linux(peer, server)
        if sys.platform == "darwin":
            return _macos(peer, server)
        if sys.platform == "win32":
            return _windows(peer, server)
    except Exception:          # noqa: BLE001 - fail closed: the person is asked instead
        return None
    return None
