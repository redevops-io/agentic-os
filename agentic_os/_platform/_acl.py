"""Does a Windows security descriptor make a file private to one user (``dacl_problem``), or keep anyone else from changing it
(``write_exposure_problem``)? Pure string logic over an SDDL string, so it is tested on every OS; ``_win32`` reads the real
descriptor, ``files.private_file_problem`` applies the first and the delegation roles file check the second."""
from __future__ import annotations

import re

_ALIASES = {"SY": "S-1-5-18", "BA": "S-1-5-32-544", "CO": "S-1-3-0", "OW": "S-1-3-4", "WD": "S-1-1-0", "BU": "S-1-5-32-545",
            "AU": "S-1-5-11", "IU": "S-1-5-4", "NU": "S-1-5-2", "AN": "S-1-5-7"}
# Principals that can always read a user's files anyway (the system, the machine's administrators) or that name the
# file's own owner. They are the Windows counterpart of "root" in a POSIX 0600 check and are not counted as exposure.
_ALWAYS_ALLOWED = frozenset({"S-1-5-18", "S-1-5-32-544", "S-1-3-0", "S-1-3-4"})
_ALLOW_ACE_TYPES = frozenset({"A", "OA", "XA", "ZA"})
# Entries that grant nothing: deny ACEs, and the audit/alarm/label entries of an S: section.
_IGNORED_ACE_TYPES = frozenset({"D", "OD", "XD", "AU", "AL", "OU", "OL", "XU", "ML", "RA", "SP", "TL"})


def _sid(token: str, resolve=None) -> str:
    """A trustee as a SID string. SDDL writes well-known accounts as two letters (``SY``, ``WD``, and ``LA`` for the machine's
    built-in Administrator, which can be the running user itself); ``resolve`` turns any other abbreviation into the real SID, and an
    abbreviation it cannot resolve stays as written and so counts as a foreign principal."""
    if token.startswith("S-") or token in _ALIASES:
        return _ALIASES.get(token, token)
    if resolve is not None:
        try:
            return resolve(token) or token
        except OSError:
            return token
    return token


_TRUSTEE = r"(?:S-[0-9-]+|[A-Z]{2})"
# The ACE flags SDDL writes: object and container inherit, no propagate, inherit-only, inherited, the two audit flags, trust protected
# and critical.
_ACE_FLAGS = frozenset({"OI", "CI", "NP", "IO", "ID", "SA", "FA", "TP", "CR"})


def _ace_flags(field: str) -> "frozenset[str] | None":
    """The flags of an ACE as a set of tokens, read two letters at a time from the start: None when anything is left over or a token is
    not a known flag (so ``OCIO``, ``IOX``, `` IO`` or ``IOIO`` never pass as inherit-only and an ACE that does not parse is refused)."""
    tokens = [field[i:i + 2] for i in range(0, len(field), 2)]
    if any(t not in _ACE_FLAGS for t in tokens) or len(set(tokens)) != len(tokens):     # an odd tail is a one-letter token: unknown
        return None
    return frozenset(tokens)


def _aces(dacl: str) -> "tuple[list[str], str] | None":
    """``(ACEs, leftover)``: the top-level ACE strings of a ``D:`` section, counting parentheses so an ACE with a conditional expression
    (nested parentheses) cannot hide the ACEs after it, and the text found OUTSIDE the parentheses (only an ``S:`` audit section marker may
    legitimately be there). None when the parentheses do not balance."""
    out, outside, depth, start = [], [], 0, 0
    for i, ch in enumerate(dacl):
        if ch == "(":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return None
            if depth == 0:
                out.append(dacl[start:i])
        elif depth == 0:
            outside.append(ch)
    return (out, "".join(outside)) if depth == 0 else None


def _dacl_aces(rest: str) -> "list[str] | str":
    """The ACE strings of the ``D:`` section of what follows the owner (an optional ``G:`` group first), or why there are none to judge:
    no DACL or a NULL one (everyone has full access), an empty one, or one that does not parse."""
    g = re.match(rf"G:({_TRUSTEE})", rest)
    if g:
        rest = rest[g.end():]
    d = re.match(r"D:", rest)
    if not d:
        return "has no DACL (every account has full access)"
    body = rest[d.end():]
    if "NO_ACCESS_CONTROL" in body:
        return "has a NULL DACL (every account has full access)"
    flags = re.match(r"[A-Z]*", body).group(0)
    after = body[len(flags):]
    if not after:
        return "has an empty DACL (nothing in it can be shown to name the running user)"
    if not after.startswith("("):
        return "has a DACL that could not be parsed"
    parsed = _aces(after)
    if parsed is None or not re.fullmatch(r"(S:[A-Z]*)?", parsed[1]):
        return "has a DACL that could not be parsed"
    return parsed[0]


def dacl_problem(sddl: str, user_sid: str, resolve=None) -> str | None:
    """Why this owner+DACL is not private to ``user_sid``, or None. Private means: a DACL exists (a missing one grants
    everyone full access), the owner is the user, the administrators or the system, and every ACE that grants access
    (inherit-only ACEs do not apply to the object itself) names the user, the system, the administrators or the
    owner. Anything else (Everyone, Users, Authenticated Users, another account, a group) is exposure, and a descriptor
    that cannot be parsed is refused."""
    m = re.match(rf"O:({_TRUSTEE})", sddl)
    if not m:
        return "its owner could not be read"
    owner = _sid(m.group(1), resolve)
    if owner not in _ALWAYS_ALLOWED | {user_sid}:
        return f"is owned by {owner}, not by the running user"
    aces = _dacl_aces(sddl[m.end():])
    if isinstance(aces, str):
        return aces
    for ace in aces:
        f = ace.split(";")
        if len(f) < 6:
            return "has a malformed ACE (fewer than six fields)"
        if f[0] in _IGNORED_ACE_TYPES:
            continue
        if f[0] not in _ALLOW_ACE_TYPES:
            return f"has an ACE of unknown type {f[0]!r}"
        flags = _ace_flags(f[1])
        if flags is None:
            return f"has an ACE whose flags {f[1]!r} could not be read"
        if "IO" in flags:
            continue
        who = _sid(f[5], resolve)
        if who not in _ALWAYS_ALLOWED | {user_sid}:
            return f"grants access to {who}, which is not the running user"
    return None


# ── write exposure: who could change a file, or what a folder holds ──────────────────────────────────────────────────────

#: NT SERVICE\TrustedInstaller, the Windows servicing account. It owns the drive root and the system folders, and only code that
#: already runs as the system can act as it, so it is trusted like the system.
TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
_RIGHTS = {"GA": 0x10000000, "GR": 0x80000000, "GW": 0x40000000, "GX": 0x20000000, "RC": 0x20000, "SD": 0x10000, "WD": 0x40000,
           "WO": 0x80000, "CC": 0x1, "DC": 0x2, "LC": 0x4, "SW": 0x8, "RP": 0x10, "WP": 0x20, "DT": 0x40, "LO": 0x80, "CR": 0x100,
           "FA": 0x1F01FF, "FR": 0x120089, "FW": 0x120116, "FX": 0x1200A0}
_DELETE, _WRITE_DAC, _WRITE_OWNER = 0x10000, 0x40000, 0x80000
_GENERIC_ALL, _GENERIC_WRITE, _MAXIMUM_ALLOWED = 0x10000000, 0x40000000, 0x2000000
#: A file: write data, append data, write extended attributes, write attributes, delete, change its DACL or owner, generic write or all.
FILE_WRITE_RIGHTS = 0x2 | 0x4 | 0x10 | 0x100 | _DELETE | _WRITE_DAC | _WRITE_OWNER | _GENERIC_WRITE | _GENERIC_ALL | _MAXIMUM_ALLOWED
#: A folder: delete or rename it, delete or rename what it holds (delete child), change its DACL or owner, generic all. Creating NEW
#: files or folders in it (add file, add subdirectory, and generic write, which maps to those) is not counted: that cannot replace an
#: entry that exists, like a sticky POSIX directory such as /tmp. Windows grants it on the drive root to Authenticated Users by default.
DIR_WRITE_RIGHTS = 0x40 | _DELETE | _WRITE_DAC | _WRITE_OWNER | _GENERIC_ALL | _MAXIMUM_ALLOWED


def _rights(field: str) -> "int | None":
    """An ACE's access mask: a hex number (``0x1301bf``) or two-letter rights (``FRFX``). None when it does not parse."""
    if re.fullmatch(r"0[xX][0-9a-fA-F]{1,8}", field):
        return int(field, 16)
    if not field or len(field) % 2 or any(field[i:i + 2] not in _RIGHTS for i in range(0, len(field), 2)):
        return None
    mask = 0
    for i in range(0, len(field), 2):
        mask |= _RIGHTS[field[i:i + 2]]
    return mask


def write_exposure_problem(sddl: str, user_sid: str, resolve=None, *, directory: bool = False) -> str | None:
    """Why someone other than the running user, the system, the administrators, TrustedInstaller or the owner could change this file
    (``directory=False``) or delete, rename or replace what this folder holds (``directory=True``), or None.

    The question of ``dacl_problem`` asked about writing only (reading is not exposure here), with TrustedInstaller trusted too. Refused:
    an owner outside that set (an owner can always rewrite the DACL); no DACL or a NULL or empty one; an ACE whose type, flags or rights do
    not parse; an allow ACE that applies to the object (inherit-only ACEs do not) and grants a right of ``FILE_WRITE_RIGHTS`` (a file) or
    ``DIR_WRITE_RIGHTS`` (a folder) to anyone else. Deny ACEs are skipped: they only ever take access away."""
    trusted = _ALWAYS_ALLOWED | {user_sid, TRUSTED_INSTALLER}
    m = re.match(rf"O:({_TRUSTEE})", sddl)
    if not m:
        return "its owner could not be read"
    owner = _sid(m.group(1), resolve)
    if owner not in trusted:
        return f"is owned by {owner}, not by the running user, the system or the administrators"
    aces = _dacl_aces(sddl[m.end():])
    if isinstance(aces, str):
        return aces
    for ace in aces:
        f = ace.split(";")
        if len(f) < 6:
            return "has a malformed ACE (fewer than six fields)"
        if f[0] in _IGNORED_ACE_TYPES:
            continue
        if f[0] not in _ALLOW_ACE_TYPES:
            return f"has an ACE of unknown type {f[0]!r}"
        flags = _ace_flags(f[1])
        if flags is None:
            return f"has an ACE whose flags {f[1]!r} could not be read"
        if "IO" in flags:
            continue
        mask = _rights(f[2])
        if mask is None:
            return f"has an ACE whose rights {f[2]!r} could not be read"
        who = _sid(f[5], resolve)
        if who not in trusted and mask & (DIR_WRITE_RIGHTS if directory else FILE_WRITE_RIGHTS):
            return f"lets {who} " + ("delete, rename or replace what it holds" if directory else "change it")
    return None
