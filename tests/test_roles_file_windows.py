"""The delegation roles file on Windows: the POSIX owner and mode checks become checks of the access control lists.

Windows has no POSIX owners or modes: ``os.stat`` reports every directory as 0o777 and a file as 0o666 or, when read-only, 0o444. So the
POSIX check that no directory above the roles file may be written by its group or by others refused every roles file there. On Windows
the same question is answered from the owner and DACL of the open file and of every folder above it (``_acl.write_exposure_problem``),
and a descriptor that cannot be read refuses the file.

This file runs on the Linux gate and in the Windows job of the tests workflow. The Windows rule is pure logic over SDDL strings, so it is
tested everywhere; the tests that force the Windows branch on POSIX replace the module's own seams (``_posix_permissions``, ``_read_dacl``,
``_running_user``), never ``os.name``. The tests marked Windows-only use real descriptors set with ``icacls``.

Synthetic file contents, ids and SIDs; scratch directories only.
"""
from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys

import pytest

from agentic_os._platform import _acl
from agentic_os.agent_gateway import delegation
from agentic_os.agent_gateway.delegation import roles_from_file

WINDOWS = sys.platform.startswith("win")
ONLY_WINDOWS = pytest.mark.skipif(not WINDOWS, reason="real Windows access control lists")
ONLY_POSIX = pytest.mark.skipif(WINDOWS, reason="POSIX modes and owners")
GOOD = {"shop-1": {"person-ops-1": "merchant_admin"}}
EVIL = {"shop-1": {"person-mallory": "merchant_admin"}}
DUPLICATE = '{"shop-1": {"person-ops-1": "merchant_admin", "person-ops-1": "viewer"}}'
USER = "S-1-5-21-1-2-3-1001"
OTHER = "S-1-5-21-1-2-3-1002"
EVERYONE, USERS, AUTH_USERS = "S-1-1-0", "S-1-5-32-545", "S-1-5-11"
SHAPE = re.escape("{tenant: {person id: role}}")
PRIVATE = f"O:{USER}D:PAI(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{USER})"


def _write(path, body, mode=0o600):
    path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    path.chmod(mode)
    return path


def _loads(roles):
    return roles("person-ops-1", "shop-1") == "merchant_admin" and roles("person-mallory", "shop-1") == ""


# ── the Windows rule, as pure logic (runs everywhere) ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("sddl", [
    PRIVATE,
    f"O:BAD:PAI(A;;FA;;;SY)(A;;FA;;;BA)(A;;0x1200a9;;;{USERS})(A;;FR;;;{EVERYONE})",        # others may read: not exposure here
    f"O:SYD:(A;;FA;;;{USER})(A;OICIIO;FA;;;{USERS})",                                        # inherit-only: not this object
    f"O:{USER}D:PAI(A;;FA;;;{USER})(D;;FA;;;{EVERYONE})",                                    # deny takes access away
    f"O:{_acl.TRUSTED_INSTALLER}D:PAI(A;;FA;;;{_acl.TRUSTED_INSTALLER})(A;;FA;;;SY)",
    f"O:{USER}D:PAI(A;;FA;;;CO)(A;;FA;;;OW)(A;;FA;;;{USER})",
])
def test_a_file_only_the_user_system_and_administrators_may_change_passes(sddl):
    assert _acl.write_exposure_problem(sddl, USER) is None


@pytest.mark.parametrize("rights", ["FA", "FW", "GA", "GW", "SD", "WD", "WO", "DC", "LC", "RP", "CR", "0x2", "0x4", "0x10000", "0X1301BF"])
@pytest.mark.parametrize("who", [EVERYONE, USERS, AUTH_USERS, OTHER])
def test_a_file_anyone_else_may_change_is_refused(rights, who):
    """``DC``, ``LC``, ``RP`` and ``CR`` are SDDL's names for the file rights write data, append data, write extended attributes and write
    attributes (0x2, 0x4, 0x10, 0x100)."""
    why = _acl.write_exposure_problem(f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;{rights};;;{who})", USER)
    assert why and who in why and "change it" in why


@pytest.mark.parametrize("rights", ["FA", "GA", "SD", "WD", "WO", "DT", "0x40", "0x10000"])
def test_a_folder_where_anyone_else_may_delete_rename_or_take_over_is_refused(rights):
    """``DT`` is SDDL's name for delete child (0x40)."""
    why = _acl.write_exposure_problem(f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;{rights};;;{USERS})", USER, directory=True)
    assert why and USERS in why and "what it holds" in why


@pytest.mark.parametrize("rights", ["0x100006", "DCLC", "GW", "FW", "0x1200a9", "FRFX"])
def test_a_folder_where_others_may_only_create_new_entries_passes(rights):
    """Like a sticky POSIX directory: creating new files or folders cannot replace one that exists. The drive root grants this to
    Authenticated Users by default. A FILE with the same rights is refused (above)."""
    sddl = f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;{rights};;;{AUTH_USERS})"
    assert _acl.write_exposure_problem(sddl, USER, directory=True) is None


def test_a_drive_root_owned_by_trusted_installer_passes_as_a_folder():
    """Owned by TrustedInstaller (the SID written out, as the CI runner's drive root reports it), with the usual default DACL where
    Authenticated Users may create folders only."""
    sddl = ("O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464D:PAI(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)"
            "(A;OICI;0x1200a9;;;BU)(A;;0x4;;;AU)(A;OICIIO;SDGXGWGR;;;AU)")
    assert _acl.write_exposure_problem(sddl, USER, directory=True) is None


@pytest.mark.parametrize("sddl,why", [
    (f"O:{OTHER}D:PAI(A;;FA;;;{USER})", "owned by"),
    (f"O:{USER}G:SY", "no DACL"),
    (f"O:{USER}D:NO_ACCESS_CONTROL", "NULL"),
    (f"O:{USER}D:", "empty"),
    (f"O:{USER}D:PAI(A;;FA;;;{USER}", "parsed"),
    (f"O:{USER}D:PAI(A;;FA;;{USERS})", "malformed"),
    (f"O:{USER}D:PAI(Q;;FA;;;{USER})", "unknown type"),
    (f"O:{USER}D:PAI(A;;QQ;;;{USER})", "rights"),
    (f"O:{USER}D:PAI(A;;F;;;{USER})", "rights"),
    ("garbage", "owner"),
])
def test_what_cannot_be_shown_safe_is_refused(sddl, why):
    for directory in (False, True):
        assert why in (_acl.write_exposure_problem(sddl, USER, directory=directory) or "")


def test_an_abbreviation_is_resolved_and_an_unresolvable_one_stays_foreign():
    sddl = "O:LAD:PAI(A;;FA;;;LA)(A;;FA;;;SY)"
    assert _acl.write_exposure_problem(sddl, USER)
    assert _acl.write_exposure_problem(sddl, USER, resolve=lambda t: USER if t == "LA" else t) is None


def _checks(sddl):
    """The three answers for one descriptor: private to the user (``dacl_problem``), the file rule, the folder rule."""
    return (_acl.dacl_problem(sddl, USER), _acl.write_exposure_problem(sddl, USER),
            _acl.write_exposure_problem(sddl, USER, directory=True))


@pytest.mark.parametrize("flags", ["OCIO", "IOX", "xIO", "IO ", " IO", "IOIO", "io", "I", "IOI", "ZZ", "OIIOx", "IO\t", "OIIOOI"])
@pytest.mark.parametrize("ace_type", ["A", "OA", "XA"])
def test_ace_flags_that_do_not_parse_are_refused_never_read_as_inherit_only(flags, ace_type):
    """Flags are read two letters at a time from the start; a partial, unknown or repeated token refuses the descriptor. Before, any
    ``IO`` found anywhere in the field made an Everyone write ACE look inherit-only, and it was skipped."""
    sddl = f"O:{USER}D:PAI(A;;FA;;;{USER})({ace_type};{flags};GA;;;{EVERYONE})"
    assert all(why and "flags" in why for why in _checks(sddl))


@pytest.mark.parametrize("flags", ["IO", "OIIO", "CIIO", "OICIIO", "IOOICI", "OICIIOID", "NPIO"])
def test_a_real_inherit_only_ace_is_still_skipped(flags):
    assert _checks(f"O:{USER}D:PAI(A;;FA;;;{USER})(A;{flags};GA;;;{EVERYONE})") == (None, None, None)


@pytest.mark.parametrize("flags", ["", "OI", "CI", "OICI", "ID", "OICIID", "NP", "SA", "FA", "TP", "CR"])
def test_an_ace_with_valid_flags_that_applies_is_still_judged(flags):
    why = _checks(f"O:{USER}D:PAI(A;;FA;;;{USER})(A;{flags};GA;;;{EVERYONE})")
    assert all(w and EVERYONE in w for w in why)


@pytest.mark.parametrize("lookalike", [USER + "0", USER[:-1], USER + "-1", "S-1-5-18-1", "S-1-5-32-5440"])
def test_sids_are_matched_exactly(lookalike):
    """A SID that only starts or ends like a trusted one is someone else, as owner and as trustee."""
    for sddl in (f"O:{lookalike}D:PAI(A;;FA;;;{USER})", f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;FA;;;{lookalike})"):
        assert all(why and lookalike in why for why in _checks(sddl))


@pytest.mark.parametrize("directory", [False, True])
def test_maximum_allowed_counts_as_write(directory):
    why = _acl.write_exposure_problem(f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;0x2000000;;;{USERS})", USER, directory=directory)
    assert why and USERS in why


# ── the Windows branch through the module's seams (runs everywhere) ──────────────────────────────────────────────────
@pytest.fixture
def as_windows(monkeypatch):
    """The Windows branch of ``roles_from_file`` with a fake descriptor reader: ``dacls`` maps a folder path, or ``"fd"`` for the open
    file, to its SDDL (anything not named is private). ``calls`` records what was read."""
    dacls, calls = {}, []

    def read(target):
        key = "fd" if isinstance(target, int) else target
        calls.append(key)
        value = dacls.get(key, PRIVATE)
        if isinstance(value, BaseException):
            raise value
        return value
    monkeypatch.setattr(delegation, "_posix_permissions", lambda: False)
    monkeypatch.setattr(delegation, "_read_dacl", read)
    monkeypatch.setattr(delegation, "_running_user", lambda: (USER, None))
    return dacls, calls


def test_the_switch_is_os_name():
    """The one place ``os.name`` is patched, around the one-line call only."""
    real = os.name
    try:
        os.name = "nt"
        on_windows = delegation._posix_permissions()
    finally:
        os.name = real
    assert on_windows is False and delegation._posix_permissions() is (real != "nt")


def test_windows_branch_loads_a_private_file_and_reads_the_file_from_its_descriptor(tmp_path, as_windows):
    _, calls = as_windows
    d = tmp_path / "conf"
    d.mkdir()
    target = _write(d / "roles.json", GOOD, 0o666)                       # POSIX modes mean nothing on this branch
    assert _loads(roles_from_file(str(target)))
    real = os.path.realpath(target)
    assert calls[0] == "fd" and calls[1] == os.path.dirname(real) and os.path.dirname(calls[-1]) == calls[-1]   # up to the root
    assert real not in calls                                             # the file is judged by the descriptor, never by its path


def test_windows_branch_refuses_a_file_anyone_else_may_change(tmp_path, as_windows):
    dacls, _ = as_windows
    dacls["fd"] = f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;0x1301bf;;;{USERS})"
    with pytest.raises(ValueError, match="the role registry lets S-1-5-32-545 change it"):
        roles_from_file(str(_write(tmp_path / "roles.json", GOOD)))


@pytest.mark.parametrize("level", [1, 2])
def test_windows_branch_refuses_a_folder_above_where_anyone_else_may_replace_entries(tmp_path, as_windows, level):
    dacls, _ = as_windows
    (tmp_path / "top" / "conf").mkdir(parents=True)
    target = _write(tmp_path / "top" / "conf" / "roles.json", GOOD)
    exposed = os.path.realpath(tmp_path / "top" / "conf") if level == 1 else os.path.realpath(tmp_path / "top")
    dacls[exposed] = f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;0x1301bf;;;{EVERYONE})"
    with pytest.raises(ValueError, match=r"the directory .* above the role registry lets S-1-1-0 delete, rename or replace"):
        roles_from_file(str(target))


def test_windows_branch_judges_the_folders_as_folders(tmp_path, as_windows):
    """Rights to create new entries in a folder above are allowed (the sticky case); the same rights on the file itself are not."""
    dacls, _ = as_windows
    target = _write(tmp_path / "roles.json", GOOD)
    create_only = f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;0x100006;;;{AUTH_USERS})"
    dacls[os.path.realpath(tmp_path)] = create_only
    assert _loads(roles_from_file(str(target)))
    dacls["fd"] = create_only
    with pytest.raises(ValueError, match="the role registry lets S-1-5-11 change it"):
        roles_from_file(str(target))


def test_windows_branch_opens_and_judges_the_resolved_path_not_the_link(tmp_path, as_windows, monkeypatch):
    """A folder link (a junction on Windows) above the roles file: the file opened is the resolved one, and the folders judged are the
    resolved chain, so an exposed real folder behind the link is found."""
    dacls, calls = as_windows
    real = tmp_path / "real"
    real.mkdir()
    _write(real / "roles.json", GOOD)
    link = tmp_path / "link"
    try:
        os.symlink(real, link, target_is_directory=True)
    except OSError as e:                                                        # Windows without the symlink privilege
        pytest.skip(f"cannot create a folder link here: {e}")
    real_open, opened = os.open, []

    def recording_open(path, *a, **k):
        opened.append(os.fspath(path))
        return real_open(path, *a, **k)
    monkeypatch.setattr(os, "open", recording_open)
    assert _loads(roles_from_file(str(link / "roles.json")))
    assert opened == [os.path.realpath(real / "roles.json")]
    assert os.path.realpath(real) in calls and os.path.abspath(link) not in calls
    dacls[os.path.realpath(real)] = f"O:{USER}D:PAI(A;;FA;;;{USER})(A;;FA;;;{EVERYONE})"
    with pytest.raises(ValueError, match=r"above the role registry lets S-1-1-0 delete, rename or replace"):
        roles_from_file(str(link / "roles.json"))


def test_windows_branch_passes_the_sid_resolver(tmp_path, as_windows, monkeypatch):
    """SDDL can name the running user by an abbreviation (``LA``, the built-in Administrator on a runner): it must be resolved."""
    dacls, _ = as_windows
    monkeypatch.setattr(delegation, "_running_user", lambda: (USER, lambda t: USER if t == "LA" else t))
    dacls["fd"] = "O:LAD:PAI(A;;FA;;;LA)(A;;FA;;;SY)"
    assert _loads(roles_from_file(str(_write(tmp_path / "roles.json", GOOD))))


def test_windows_branch_refuses_a_file_or_folder_owned_by_someone_else(tmp_path, as_windows):
    dacls, _ = as_windows
    target = _write(tmp_path / "roles.json", GOOD)
    dacls["fd"] = f"O:{OTHER}D:PAI(A;;FA;;;{USER})"
    with pytest.raises(ValueError, match="the role registry is owned by"):
        roles_from_file(str(target))
    dacls.clear()
    dacls[os.path.realpath(tmp_path)] = f"O:{OTHER}D:PAI(A;;FA;;;{USER})"
    with pytest.raises(ValueError, match="above the role registry is owned by"):
        roles_from_file(str(target))


@pytest.mark.parametrize("failure", [OSError(5, "Access is denied"), AttributeError("no WinDLL"), ImportError("msvcrt")])
@pytest.mark.parametrize("where", ["fd", "folder"])
def test_windows_branch_refuses_when_a_descriptor_cannot_be_read(tmp_path, as_windows, failure, where):
    dacls, _ = as_windows
    target = _write(tmp_path / "roles.json", GOOD)
    dacls["fd" if where == "fd" else os.path.realpath(tmp_path)] = failure
    with pytest.raises(ValueError, match="could not have its access control list read"):
        roles_from_file(str(target))


def test_windows_branch_refuses_when_the_running_user_cannot_be_read(tmp_path, as_windows, monkeypatch):
    def broken():
        raise OSError(1314, "A required privilege is not held by the client")
    monkeypatch.setattr(delegation, "_running_user", broken)
    with pytest.raises(ValueError, match="could not have its access control list read"):
        roles_from_file(str(_write(tmp_path / "roles.json", GOOD)))


def test_windows_branch_still_refuses_duplicates_and_bad_shapes(tmp_path, as_windows):
    with pytest.raises(ValueError, match="twice"):
        roles_from_file(str(_write(tmp_path / "dup.json", DUPLICATE)))
    with pytest.raises(ValueError, match=SHAPE):
        roles_from_file(str(_write(tmp_path / "list.json", "[]")))


@ONLY_POSIX
def test_windows_branch_still_refuses_what_is_not_a_regular_file(tmp_path, as_windows):
    fifo = tmp_path / "roles.fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ValueError, match="regular file"):
        roles_from_file(str(fifo))


def test_without_the_windows_reader_the_seam_fails_closed(tmp_path, monkeypatch):
    """Off Windows the real ``_read_dacl`` cannot work (no ``_win32``): the Windows branch forced without a fake reader refuses."""
    if WINDOWS:
        pytest.skip("the real reader works here")
    monkeypatch.setattr(delegation, "_posix_permissions", lambda: False)
    with pytest.raises(ValueError, match="could not have its access control list read"):
        roles_from_file(str(_write(tmp_path / "roles.json", GOOD)))


# ── the real system: Linux, macOS and, in the Windows job, Windows ────────────────────────────────────────────────────
def test_a_valid_roles_file_in_a_fresh_folder_loads(tmp_path):
    """The OI-3 regression: on Windows every folder read as 0o777, so this was refused everywhere."""
    d = tmp_path / "conf"
    d.mkdir()
    assert _loads(roles_from_file(str(_write(d / "roles.json", GOOD))))


def test_a_read_only_roles_file_loads(tmp_path):
    target = _write(tmp_path / "roles.json", GOOD, 0o400)
    try:
        assert _loads(roles_from_file(str(target)))
    finally:
        target.chmod(0o600)


def test_a_person_named_twice_is_still_refused(tmp_path):
    with pytest.raises(ValueError, match="twice"):
        roles_from_file(str(_write(tmp_path / "roles.json", DUPLICATE)))


@pytest.mark.parametrize("body", ["[]", '"x"', "null", '{"shop-1": ["person-ops-1"]}', '{"shop-1": "merchant_admin"}',
                                  '{"shop-1": {"person-ops-1": 1}}', '{"shop-1": {"person-ops-1": null}}',
                                  '{"shop-1": {"person-ops-1": ["merchant_admin"]}}'])
def test_another_shape_is_refused(tmp_path, body):
    with pytest.raises(ValueError, match=SHAPE):
        roles_from_file(str(_write(tmp_path / "roles.json", body)))


def test_a_file_renamed_over_the_open_one_is_never_read(tmp_path, monkeypatch):
    """On POSIX the rename succeeds and the open descriptor still reads the old file; on Windows the rename itself is refused while the
    file is open. Either way the file read is the one opened."""
    target = _write(tmp_path / "roles.json", GOOD)
    evil = _write(tmp_path / "evil.json", EVIL)
    real_open = os.open
    renamed = []

    def open_then_swap(path, *a, **k):
        fd = real_open(path, *a, **k)
        if os.fspath(path) == os.path.realpath(target):
            try:
                os.replace(evil, target)
                renamed.append(True)
            except PermissionError:
                renamed.append(False)                                           # Windows: no delete sharing on the open file
        return fd
    monkeypatch.setattr(os, "open", open_then_swap)
    roles = roles_from_file(str(target))
    assert renamed == [not WINDOWS]
    assert _loads(roles)


def test_the_file_is_opened_in_binary_mode_where_that_exists(tmp_path, monkeypatch):
    """``O_BINARY`` (Windows): no text-mode translation of the bytes read. Off Windows a stand-in bit is set and removed again before
    the real open."""
    stand_in = getattr(os, "O_BINARY", None)
    if stand_in is None:
        stand_in = 1 << 30
        assert not (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)) & stand_in
        monkeypatch.setattr(os, "O_BINARY", stand_in, raising=False)
        strip = True
    else:
        strip = False
    real_open, seen = os.open, []

    def recording_open(path, flags, *a, **k):
        seen.append(flags)
        return real_open(path, flags & ~stand_in if strip else flags, *a, **k)
    monkeypatch.setattr(os, "open", recording_open)
    assert _loads(roles_from_file(str(_write(tmp_path / "roles.json", GOOD))))
    assert seen and seen[0] & stand_in


def test_the_descriptor_is_closed_when_the_file_is_refused(tmp_path, monkeypatch):
    target = _write(tmp_path / "roles.json", GOOD)
    real_open, real_close, real_fstat = os.open, os.close, os.fstat
    opened, closed = [], []

    def tracking_open(*a, **k):
        fd = real_open(*a, **k)
        opened.append(fd)
        return fd

    def tracking_close(fd):
        closed.append(fd)
        return real_close(fd)
    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "close", tracking_close)
    # the roles file's descriptor reports a directory: refused after the open (any other descriptor is left alone)
    monkeypatch.setattr(os, "fstat", lambda fd: os.stat(tmp_path) if fd in opened else real_fstat(fd))
    with pytest.raises(ValueError, match="regular file"):
        roles_from_file(str(target))
    assert opened and closed == opened


# ── POSIX unchanged ──────────────────────────────────────────────────────────────────────────────────────────────────
@ONLY_POSIX
def test_on_posix_the_same_files_are_still_refused(tmp_path, monkeypatch):
    assert delegation._posix_permissions()
    d = tmp_path / "conf"
    d.mkdir()
    target = _write(d / "roles.json", GOOD)
    d.chmod(0o777)
    try:
        with pytest.raises(ValueError, match="directory .* must not be writable"):
            roles_from_file(str(target))
    finally:
        d.chmod(0o700)
    target.chmod(0o666)
    with pytest.raises(ValueError, match="a role registry must not be writable"):
        roles_from_file(str(target))
    target.chmod(0o600)
    me = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: me + 4242)
    with pytest.raises(ValueError, match="the directory .* must be owned"):
        roles_from_file(str(target))
    monkeypatch.setattr(delegation, "_check_directories", lambda path, target: None)   # the folders pass: the file's own owner check
    with pytest.raises(ValueError, match="a role registry must be owned by this process's user or root"):
        roles_from_file(str(target))


@ONLY_POSIX
def test_on_posix_the_access_control_lists_are_never_read(tmp_path, monkeypatch):
    def boom(target):
        raise AssertionError("the Windows reader was called on POSIX")
    monkeypatch.setattr(delegation, "_read_dacl", boom)
    assert _loads(roles_from_file(str(_write(tmp_path / "roles.json", GOOD))))


@ONLY_POSIX
def test_on_posix_a_link_swapped_in_after_the_path_is_resolved_is_refused(tmp_path, monkeypatch):
    """``O_NOFOLLOW``: the resolved path is opened without following a link that appeared there since."""
    target = _write(tmp_path / "roles.json", GOOD)
    evil = _write(tmp_path / "evil.json", EVIL)
    real_open = os.open

    def swap_then_open(path, *a, **k):
        if os.fspath(path) == os.path.realpath(target):
            os.unlink(target)
            os.symlink(evil, target)
        return real_open(path, *a, **k)
    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(OSError) as e:
        roles_from_file(str(target))
    assert e.value.errno == errno.ELOOP


# ── real Windows access control lists (the Windows job) ─────────────────────────────────────────────────────────────
def _icacls(*args):
    r = subprocess.run(["icacls", *map(str, args)], capture_output=True, text=True)
    assert r.returncode == 0, f"icacls {args}: {r.stdout}{r.stderr}"


@ONLY_WINDOWS
def test_on_windows_a_writable_roles_file_of_the_user_loads(tmp_path):
    target = tmp_path / "roles.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    assert _loads(roles_from_file(str(target)))


@ONLY_WINDOWS
@pytest.mark.parametrize("who", [EVERYONE, USERS])
def test_on_windows_a_file_everyone_or_users_may_change_is_refused(tmp_path, who):
    target = tmp_path / "roles.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    _icacls(target, "/grant", f"*{who}:(M)")
    with pytest.raises(ValueError, match=f"the role registry lets {who} change it"):
        roles_from_file(str(target))


@ONLY_WINDOWS
@pytest.mark.parametrize("who,rights", [(EVERYONE, "M"), (USERS, "M"), (USERS, "DC")])
@pytest.mark.parametrize("level", [1, 2])
def test_on_windows_a_folder_above_others_may_change_is_refused(tmp_path, who, rights, level):
    """Granted on that folder only (no inheritance), so the file and the other folders stay private."""
    (tmp_path / "top" / "conf").mkdir(parents=True)
    target = tmp_path / "top" / "conf" / "roles.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    _icacls(tmp_path / "top" / "conf" if level == 1 else tmp_path / "top", "/grant", f"*{who}:({rights})")
    with pytest.raises(ValueError, match=f"above the role registry lets {who} delete, rename or replace"):
        roles_from_file(str(target))


@ONLY_WINDOWS
def test_on_windows_a_folder_where_users_may_only_create_entries_loads(tmp_path):
    d = tmp_path / "conf"
    d.mkdir()
    target = d / "roles.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    _icacls(d, "/grant", f"*{USERS}:(WD,AD)")
    assert _loads(roles_from_file(str(target)))


@ONLY_WINDOWS
def test_on_windows_a_folder_whose_descriptor_cannot_be_read_is_refused(tmp_path):
    """A real read failure: the folder is given to the system and the running user is denied read-control on it, so
    ``GetNamedSecurityInfoW`` fails with access denied. The file inside still opens (traversal needs no right on the folder)."""
    from agentic_os._platform import _win32
    me = _win32.current_user_sid()
    d = tmp_path / "conf"
    d.mkdir()
    target = d / "roles.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    _icacls(d, "/setowner", "*S-1-5-18")
    _icacls(d, "/deny", f"*{me}:(RC)")
    try:
        with pytest.raises(ValueError, match="above the role registry could not have its access control list read"):
            roles_from_file(str(target))
    finally:                                                    # best effort: owner again first (an owner may always read the DACL)
        for args in (("/setowner", f"*{me}"), ("/remove:d", f"*{me}")):
            subprocess.run(["icacls", str(d), *args], capture_output=True, text=True)


@ONLY_WINDOWS
def test_on_windows_a_reader_failure_is_refused(tmp_path, monkeypatch):
    def broken(target):
        raise OSError(5, "Access is denied")
    monkeypatch.setattr(delegation, "_read_dacl", broken)
    target = tmp_path / "roles.json"
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    with pytest.raises(ValueError, match="could not have its access control list read"):
        roles_from_file(str(target))
